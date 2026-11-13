"""Explicit, versioned task checkpoints. Loading cannot authorize capture or file access."""

import json
import os
import time
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from otsc.context import ContextStore
from otsc.models import Artifact, Assistance, ContextItem, Observation, ObservedFile, Record, safe_relative_path
from otsc.output_browser import BrowserState
from otsc.output_history import MAX_OUTPUTS, OutputSnapshot
from otsc.practice import PracticeState
from otsc.privacy import app_directory, atomic_private_write, redact
from otsc.task_setup import TaskSetup
from otsc.window_state import ViewCheckpoint

MAX_CHECKPOINT_BYTES = 64_000_000


class ContextCheckpoint(Record):
    capture_filter_version: str = ""
    goal: str = Field(max_length=200_000)
    project_hint: str = Field(max_length=2000)
    observations: list[Observation] = Field(max_length=1000)
    files: dict[str, list[ObservedFile]]
    previous_task: str
    previous_summary: str
    open_questions: list[str]
    constraints: list[str] = Field(default_factory=list, max_length=20)
    decisions: list[str] = Field(default_factory=list, max_length=20)
    context_items: list[ContextItem] = Field(default_factory=list, max_length=80)
    retained_sources: list[Observation] = Field(default_factory=list, max_length=1000)
    unreviewed_sources: list[Observation] = Field(default_factory=list)
    pending_memory_ids: list[str] = Field(default_factory=list)
    retired_files: dict[str, dict] = Field(default_factory=dict)
    previous_answer: str = Field(default="{}", max_length=300000)
    previous_artifacts: str | None = Field(default=None, max_length=300000)
    task_plan: str = Field(default="{}", max_length=150000)


class SessionDocument(Record):
    version: Literal[1] = 1
    saved_at: float
    context: ContextCheckpoint
    current: Assistance | None
    history: list[Assistance] = Field(max_length=12)
    displayed_artifacts: list[Artifact]
    selected_id: str
    selected_view: str
    pinned: bool
    base_hashes: dict[str, str]
    artifact_bases: dict[str, dict[str, str]] = Field(default_factory=dict)
    outputs: list[OutputSnapshot] = Field(default_factory=list, max_length=MAX_OUTPUTS + 1)
    selected_output_id: str | None = None
    output_browser: BrowserState | None = None
    debug_mode: bool = False
    view: ViewCheckpoint | None = None
    practice: PracticeState | None = None
    task_setup: TaskSetup | None = None

    @field_validator("task_setup", mode="before")
    @classmethod
    def optional_task_setup(cls, value):
        try:
            return TaskSetup.from_saved(value) if value is not None else None
        except (ValueError, TypeError):
            return None

    @field_validator("practice", mode="before")
    @classmethod
    def optional_practice(cls, value):
        try:
            return PracticeState.model_validate(value) if value is not None else None
        except (ValueError, TypeError):
            # Damaged optional controls must not prevent restoring the task itself.
            return None


def checkpoint(context, coordinator, *, displayed_artifacts=(), selected_id="", selected_view="Artifact", output_history=None,
               output_browser=None, debug_mode=False):
    with context._lock:
        observations = [o.model_copy(update={"image_path": ""}, deep=True) for o in context.observations]
        present = {**context.retained_sources, **{o.id: o for o in context.observations}}
        state = ContextCheckpoint(
            capture_filter_version=context.capture_filter_version,
            goal=context.goal,
            project_hint=context.repo_root,
            observations=observations,
            files=context.files,
            previous_task=context.previous_task,
            previous_summary=context.previous_summary,
            open_questions=list(context.open_questions),
            constraints=list(context.constraints),
            decisions=list(context.decisions),
            context_items=list(context.context_items.values()),
            retained_sources=[o.model_copy(update={"image_path": ""}, deep=True) for o in context.retained_sources.values()],
            unreviewed_sources=[o.model_copy(update={"image_path": ""}, deep=True)
                                for _, o in (context.pending_memory or {}).values() if present.get(o.id) != o],
            pending_memory_ids=list(context.pending_memory or {}),
            retired_files=context.retired_files,
            previous_answer=context.previous_answer,
            previous_artifacts=context.previous_artifacts,
            task_plan=context.task_plan,
        )
        return SessionDocument(
            saved_at=time.time(),
            context=state,
            current=coordinator.current,
            history=coordinator.history[-12:],
            displayed_artifacts=list(displayed_artifacts),
            selected_id=selected_id,
            selected_view=selected_view,
            pinned=output_browser.frozen if output_browser is not None else output_history.frozen if output_history is not None else coordinator.pinned,
            base_hashes={},
            artifact_bases=getattr(coordinator, "artifact_bases", {}),
            outputs=output_history.entries if output_history is not None else [],
            selected_output_id=output_history.selected_id if output_history is not None else None,
            output_browser=output_browser.state.model_copy(deep=True) if output_browser is not None else None,
            debug_mode=debug_mode,
        )


def save_session(document, path=None):
    target = (
        Path(path)
        if path
        else app_directory() / "sessions" / f"task-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000000:06d}.json"
    )
    payload = document.model_dump_json(indent=2)
    # Field-level content was already redacted at intake. Preserve code/annotations
    # exactly instead of running a JSON-breaking regex across the serialized object.
    if len(payload.encode()) > MAX_CHECKPOINT_BYTES:
        raise ValueError("This session exceeds the 64 MB checkpoint limit")
    atomic_private_write(target, payload)
    return target


def load_session(path, *, max_bytes=MAX_CHECKPOINT_BYTES):
    path = Path(path)
    if path.stat().st_size > max_bytes:
        raise ValueError("Session file exceeds the checkpoint limit")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Session file exceeds the checkpoint limit")
    document = SessionDocument.model_validate_json(data)
    if len(document.context.files) > 60 or any(len(items) > 8 for items in document.context.files.values()):
        raise ValueError("Session contains too many observed file versions")
    for name, fragments in document.context.files.items():
        if not safe_relative_path(name) or any(f.path != name for f in fragments):
            raise ValueError("Session contains an invalid observed path")
    if any(
        not safe_relative_path(name) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
        for name, value in document.base_hashes.items()
    ):
        raise ValueError("Session contains invalid base hashes")
    if len(document.artifact_bases) > 256:
        raise ValueError("Session contains too many proposal bases")
    for key, base in document.artifact_bases.items():
        if (
            len(key) != 64
            or set(base) != {"path", "base_hash"}
            or not safe_relative_path(base["path"])
            or len(base["base_hash"]) != 64
        ):
            raise ValueError("Session contains an invalid proposal base")
    # Paths in an imported file are data, never permission to open a local image.
    browser_sources = [o for stream in document.output_browser.types.values() for version in stream.versions
                       for o in version.sources] if document.output_browser else []
    for observation in [*document.context.observations, *document.context.retained_sources, *document.context.unreviewed_sources,
                        *(o for output in document.outputs for o in output.sources), *browser_sources]:
        observation.image_path = ""
        observation.text = redact(observation.text)
    if not isinstance(json.loads(document.context.previous_answer), dict):
        raise ValueError("Saved previous answer must be an object")
    if not isinstance(json.loads(document.context.task_plan), dict):
        raise ValueError("Saved task plan must be an object")
    if document.context.previous_artifacts is not None and not isinstance(json.loads(document.context.previous_artifacts), list):
        raise ValueError("Saved prior artifacts must be a list")
    ids = [output.id for output in document.outputs]
    if len(ids) != len(set(ids)) or (document.selected_output_id is not None and document.selected_output_id not in ids):
        raise ValueError("Saved output selection is invalid")
    return document


def restore_context(document, *, authorized_project=""):
    saved = document.context
    context = ContextStore()  # Fresh session ID makes all old running jobs stale.
    context.capture_filter_version = saved.capture_filter_version
    context.goal = redact(saved.goal)
    context.observations = [o.model_copy(deep=True) for o in saved.observations]
    context.files = {name: [f.model_copy(deep=True) for f in fragments] for name, fragments in saved.files.items()}
    context.previous_task, context.previous_summary = saved.previous_task, saved.previous_summary
    context.open_questions = tuple(saved.open_questions[:20])
    context.constraints, context.decisions = tuple(saved.constraints), tuple(saved.decisions)
    context.previous_artifacts = saved.previous_artifacts if saved.previous_artifacts is not None else json.dumps(
        [a.model_dump(exclude={"annotations"}) for a in document.displayed_artifacts])
    context.repo_root = authorized_project if authorized_project and authorized_project == saved.project_hint else ""
    context.verified_files = {}  # Always re-read authorized source before treating it as current.
    context.restored = True
    context.revision = 1
    context.task_revision = context.evidence_revision = 1
    context.context_items = {item.id: item.model_copy(deep=True) for item in saved.context_items}
    context.retained_sources = {o.id: o.model_copy(deep=True) for o in saved.retained_sources}
    pending_ids = set(saved.pending_memory_ids)
    context.pending_memory = {o.id: (0, o.model_copy(deep=True))
                              for o in [*saved.retained_sources, *saved.observations, *saved.unreviewed_sources]
                              if o.id in pending_ids}
    context.retired_files = dict(saved.retired_files)
    context.previous_answer = saved.previous_answer
    context.task_plan = saved.task_plan
    return context
