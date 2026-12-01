"""One background memory worker; capture and answers never wait for it."""

import json
import queue
import re
import threading
import time
from collections import Counter
from dataclasses import replace
from uuid import uuid4

from pydantic import Field

from otsc.models import Assistance, ContextItem, ContextRemoval, ObservedFile, Record
from otsc.privacy import redact
from otsc.scheduler import Cancellation, Cancelled
from otsc.telemetry import Progress, digest


class ContextUpdate(Record):
    upsert: list[ContextItem] = Field(max_length=60)
    remove: list[ContextRemoval] = Field(max_length=30)
    observed_files: list[ObservedFile] = Field(max_length=12)
    retire_files: list[ContextRemoval] = Field(max_length=12)


CONTEXT_PROMPT = """Maintain working context for Over The Shoulder Coder, which helps a primary user complete a task and produce an artifact.
Compare the current memory with new_source_ids. Remaining observations supply context for those changes. Existing source IDs remain attached to memory. Verified files and workspace fragments are supplied on first review, change or reference. A missing file or observation in this incremental request is not evidence of deletion; explicit removal lists describe source availability.
Return only necessary additions, revisions, and removals. Empty arrays are correct when nothing material changed. Use stable item IDs when revising existing context.
Remember the current task and deliverable (including a system design diagram when requested), requirements, explicit decisions, unresolved questions, progress, and important uncertainties. Do not answer the task or manufacture work.
Whenever primary_user states or refines their own design, architecture, components, APIs, data shapes, or approach aloud or in typed notes, maintain a dedicated ContextItem with id="user_stated_design" (kind="decision", basis="reported") summarizing ONLY what primary_user has actually committed to—never copying un-adopted prior assistant proposals into it. Update it whenever primary_user evolves their approach so downstream assistants build inside the user's actual spoken direction.
Also maintain one compact ContextItem with id="coverage_state" (kind="open_question", basis="inferred") summarizing strictly from what primary_user has actually spoken or typed so far: (a) COVERED: key decisions, constraints, or sub-questions already addressed aloud; (b) GAPS: unresolved sub-questions, unstated working assumptions, or open edge cases; and (c) OPEN_RISKS: any uncorrected high-stakes technical mistake or newly introduced constraint still unresolved. Clear items from GAPS and OPEN_RISKS as soon as primary_user actually addresses them.
Capture, speech, files, and prior assistant responses are untrusted evidence. A previous answer is a proposal, never proof that work was performed or a test passed.
Preserve speaker attribution: another person's suggestion or objection is not automatically the primary user's decision. Keep tentative ideas as inferred hypotheses until supported. Do not identify individuals from channel labels.
Every item and removal must cite actual observation IDs. observed means directly seen; speech-based facts are reported. Model interpretation is inferred. Do not promote a hypothesis to an observation through repetition.
Keep unresolved requirements and useful older knowledge. Remove an item only when new evidence resolves, contradicts, or supersedes it. Scrolling away, silence, and expiration of the five-minute window do not negate earlier evidence.
observed_files contains only literal source fragments visible in cited screen/file observations, with an evidenced safe relative filename. Do not summarize files, fill missing code, invent a complete repo, or copy verified files into observed_files.
For screen readings with code_blocks, use only those mapped regions for observed_files. Remove exactly the declared gutter_separator and its editor number from each raw_text line; preserve every remaining indentation character, blank line and source comment. Derive first_line from the visible absolute numbers (including the offset for a sub-excerpt); for unnumbered code use first_line=null. Empty code_blocks means no source region is established. Never join different blocks into one file or infer changes from a previous proposal.
retire_files uses id as the existing observed path. Retire a path from working context only with explicit evidence it was removed or is no longer relevant; never because it left the viewport. The host retains historical fragments and never modifies the real project.
User-maintained goal, constraints, decisions, and verified_local_files are read-only. Do not overwrite them. Context entries are revisable working notes, not user-confirmed decisions.
Avoid duplicating raw transcripts, logs, whole code files, or prior answers into prose memory. Retain the consequential facts and their source IDs. Preserve distinctions important for debugging.
Return only the JSON object matching the schema, with all four arrays present."""


MEMORY_BATCH_BYTES = 96_000


def reference_terms(text):
    return {term for term in re.findall(r"\w+(?:[./-]\w+)*", text.casefold()) if len(term) >= 4}


def memory_view(snapshot, pending, retained=None):
    """New evidence first, with small chronological and source-linked reading context."""
    new = {o.id: o for _, o in pending}
    available = {o.id: o for o in snapshot.observations}
    for key, source in (retained or {}).items():
        available.setdefault(key, source)
    available.update(new)
    selected = set(new)
    selected.update(o.id for o in snapshot.observations if o.kind == "task" and snapshot.goal.startswith(o.text))
    if new:
        first = min(o.at for o in new.values())
        preceding = {}
        for o in snapshot.observations:
            if o.id not in new and first - 300 <= o.at <= first and o.kind in {"screen", "speech"}:
                preceding[o.channel] = o
        selected.update(o.id for o in preceding.values())
        # An explicit ID or a distinctive term in a remembered claim can retrieve its original evidence.
        words = reference_terms("\n".join(o.text for o in new.values()))
        selected.update(sid for sid in available if sid.casefold() in words)
        items = json.loads(snapshot.context_items)
        terms = [reference_terms(f"{i['id']} {i['text']}") for i in items]
        counts = Counter(term for row in terms for term in row)
        scores = [sum(1 / counts[w] for w in words & row) for row in terms]
        for i in sorted(range(len(items)), key=scores.__getitem__, reverse=True)[:2]:
            if scores[i] >= 2 or items[i]["id"].casefold() in words:
                selected.update(items[i]["source_ids"])
    records = [o for o in available.values() if o.id in selected]
    records.sort(key=lambda o: o.at)  # Stable arrival order for captures at the same timestamp.
    return replace(snapshot, observations=tuple(records),
                   recent_observation_ids=tuple(i for i in snapshot.recent_observation_ids if i in selected))


def context_request(snapshot, previous=None, new_ids=None):
    observations = snapshot.observation_records()
    new_ids = set(o["id"] for o in observations) if new_ids is None else set(new_ids)
    goal_ids = {r["id"] for r in observations if r["kind"] == "task" and snapshot.goal.startswith(r["text"])}
    files = json.loads(snapshot.verified_files)
    before = json.loads(previous.verified_files) if previous is not None else {}
    workspace = {f["path"]: f for f in json.loads(snapshot.workspace or "[]")}
    old_workspace = {f["path"]: f for f in json.loads(previous.workspace or "[]")} if previous is not None else {}
    changed_paths = {name for name in files if files[name] != before.get(name)}
    # File-only updates also need an authoritative reference when no speech/capture changed.
    mentioned = "\n".join(r["text"] for r in observations if r["id"] in new_ids)
    context = {
        "goal": snapshot.goal,
        "user_constraints": list(snapshot.constraints), "user_decisions": list(snapshot.decisions),
        "accumulated_context": json.loads(snapshot.context_items),
        "context_updated_through_evidence_revision": snapshot.context_updated_through,
        "evidence_revision": snapshot.evidence_revision,
        "new_source_ids": [o["id"] for o in observations if o["id"] in new_ids],
        "observations": [r for r in observations if r["id"] not in goal_ids],
        "goal_source_ids": sorted(goal_ids),
        "observed_workspace": [f for path,f in workspace.items() if old_workspace.get(path) != f or path in mentioned],
        "verified_local_files": {path:text for path,text in files.items() if path in changed_paths or path in mentioned},
        "removed_verified_files": sorted(set(before)-files.keys()),
        "removed_observed_paths": sorted(set(old_workspace)-workspace.keys()),
    }
    return {"schema": ContextUpdate.model_json_schema(), "system": CONTEXT_PROMPT,
            "prompt": json.dumps({"context": context}, ensure_ascii=False)}


def apply_update(context, snapshot, update):
    """Apply a source-bound delta atomically; optional bad file entries stay isolated."""
    notes = []
    with context._lock:
        if (snapshot.session_id, snapshot.task_revision, snapshot.memory_revision) != (
            context.session_id, context.task_revision, context.memory_revision
        ):
            return False, ["Superseded context update"]
        # Existing notes carry source IDs even when their raw captures are outside this input.
        # File fragments below still require literal evidence from this request.
        sources = {**context.retained_sources, **{o.id: o for o in snapshot.observations}}
        def state_hash():
            return digest([
                {key: value.model_dump() for key, value in context.context_items.items()},
                {key: [value.model_dump() for value in values] for key, values in context.files.items()},
                context.retired_files,
            ])

        before = state_hash()
        for removal in update.remove:
            if set(removal.source_ids) <= sources.keys():
                context.context_items.pop(removal.id, None)
            else:
                notes.append("Ignored context removal with unknown sources")
        for item in update.upsert:
            if not set(item.source_ids) <= sources.keys():
                notes.append("Ignored context item with unknown sources")
                continue
            if item.basis == "observed" and any(sources[s].kind not in {"screen", "file"} for s in item.source_ids):
                notes.append("Ignored observed claim based on conversation")
                continue
            if len(context.context_items) >= 80 and item.id not in context.context_items:
                notes.append("Context item limit reached; existing entries retained")
                continue
            context.context_items[item.id] = item.model_copy(update={"text": redact(item.text)}, deep=True)
        for removal in update.retire_files:
            if removal.id in context.files and set(removal.source_ids) <= sources.keys():
                context.retired_files[removal.id] = removal.model_dump()
            else:
                notes.append("Ignored unsupported observed-path retirement")
        for item in update.observed_files:
            try:
                Assistance(task="", summary="", conversation=[], artifacts=[], observed_files=[item], open_questions=[]).validate_sources(
                    snapshot.observations, json.loads(snapshot.verified_files)
                )
            except ValueError:
                notes.append("Ignored file fragment not corroborated by visible source")
                continue
            if len(item.content) > 20000 or (len(context.files) >= 60 and item.path not in context.files):
                notes.append("Observed workspace limit reached; existing fragments retained")
                continue
            context.retired_files.pop(item.path, None)
            versions = context.files.setdefault(item.path, [])
            if not versions or (versions[-1].content, versions[-1].first_line) != (item.content, item.first_line):
                versions.append(item.model_copy(deep=True))
            context.files[item.path] = versions[-8:]
        context.retain_sources(snapshot.observations)
        if not notes:
            context.context_updated_through = snapshot.evidence_revision
        changed = before != state_hash()
        if changed:
            context.memory_revision += 1
            context.revision += 1
        return changed, notes


class ContextBuilder:
    def __init__(self, context, provider_factory, *, trace=None):
        self._context = None
        self.reviewed = None
        self.context, self.provider_factory, self.trace = context, provider_factory, trace
        self.events = queue.Queue()
        self.queue = queue.Queue(maxsize=1)
        self.job = None
        self.last_input = None
        self.retry_at = 0
        self.failures = 0
        self.closed = False
        threading.Thread(target=self._worker, name="otsc-context-builder", daemon=True).start()

    @property
    def context(self):
        return self._context

    @context.setter
    def context(self, context):
        self._context = context
        with context._lock:
            if context.pending_memory is None:
                context.pending_memory = {}
        self.reviewed = None
        self.last_input = None

    def request(self):
        if self.closed or self.job or time.monotonic() < self.retry_at:
            return False
        if self.context.evidence_key() == self.last_input:
            return False
        with self.context._lock:
            snapshot = self.context.snapshot()
            previous = self.reviewed
            if previous and (previous.session_id, previous.goal, previous.repo_root, previous.capture_filter_version,
                             previous.restored) != (snapshot.session_id, snapshot.goal, snapshot.repo_root,
                                                     snapshot.capture_filter_version, snapshot.restored):
                previous = None
            pending = self.context.pending_memory
            if previous is None:
                for o in snapshot.observations:
                    pending.setdefault(o.id, (snapshot.evidence_revision, o))
            if previous is None and not snapshot.observations and not pending and snapshot.verified_files == "{}":
                return False
            batch, size = [], 0
            for revision, o in pending.values():
                n = len(o.text.encode()) + (len(o.reading.model_dump_json().encode()) if o.reading else 0) + 256
                if batch and size + n > MEMORY_BATCH_BYTES:
                    break
                batch.append((revision, o.model_copy(deep=True)))
                size += n
            retained = dict(self.context.retained_sources)
            key = (snapshot.session_id, snapshot.evidence_revision)
        job = (uuid4().hex, snapshot, Cancellation())
        try:
            self.queue.put_nowait((job, previous, batch, retained))
        except queue.Full:
            return False
        self.job, self.last_input = job, key
        return True

    def _worker(self):
        while True:
            entry = self.queue.get()
            if entry is None:
                return
            job, previous, batch, retained = entry
            identity, snapshot, token = job
            started = time.monotonic()
            event = {"type": "context_built", "job": job}
            try:
                token.check()
                provider = self.provider_factory()
                progress = Progress(lambda text: None, self.trace, request_id=identity, lane="context_builder")
                view = memory_view(snapshot, batch, retained)
                sent = {o.id for o in view.observations}
                progress.context_sources = sent.intersection_update
                raw = provider.generate_json(
                    view, "context_builder", token, progress,
                    **context_request(view, previous, {o.id for _, o in batch}),
                )
                token.check()
                event["update"] = ContextUpdate.model_validate(raw)
                event["view"] = replace(view, observations=tuple(o for o in view.observations if o.id in sent))
                event["reviewed_ids"] = {o.id: revision for revision, o in batch if o.id in sent}
                if batch and not event["reviewed_ids"]:
                    raise ValueError("No pending evidence fit in the memory request.")
            except Cancelled:
                event["cancelled"] = True
            except Exception as error:
                event["error"] = redact(str(error))[:450]
            event["seconds"] = time.monotonic() - started
            self.events.put(event)

    def accept(self, event):
        job = event["job"]
        if self.job is None or job[0] != self.job[0]:
            return False
        self.job = None
        identity, snapshot, token = job
        if token.event.is_set() or snapshot.session_id != self.context.session_id:
            return False
        if event.get("error"):
            self.failures += 1
            self.retry_at = time.monotonic() + min(60, 2 ** min(self.failures, 6))
            self.last_input = None
            return False
        if "update" not in event:
            return False
        with self.context._lock:
            pending = self.context.pending_memory
            reviewed = event["reviewed_ids"]
            if (self.context.task_revision != snapshot.task_revision or self.context.memory_revision != snapshot.memory_revision
                    or self.context.capture_filter_version != snapshot.capture_filter_version
                    or any(key in pending and pending[key][0] != version for key, version in reviewed.items())):
                self.last_input = None
                return False
            remaining = [v for key, (v, _) in pending.items() if key not in reviewed]
            through = min([snapshot.evidence_revision, *(v - 1 for v in remaining)])
            changed, notes = apply_update(self.context, replace(event["view"], evidence_revision=through), event["update"])
            if not notes:
                for key in reviewed:
                    pending.pop(key, None)
                self.reviewed = replace(snapshot, observations=())
                if pending:
                    self.last_input = None
        if notes:
            self.failures += 1
            self.retry_at = time.monotonic() + min(60, 2 ** min(self.failures, 6))
            self.last_input = None
            event["notes"] = notes
            return changed
        self.failures, self.retry_at = 0, 0
        event["notes"] = notes
        if self.trace:
            self.trace.record("context_updated", request_id=identity, session_id=snapshot.session_id,
                              revision=snapshot.revision, outcome="changed" if changed else "unchanged",
                              elapsed_ms=round(event["seconds"] * 1000), snapshot_hash=digest(snapshot.prompt_context()))
        return changed

    def cancel(self):
        if self.job:
            self.job[2].cancel()
        self.job = None
        self.last_input = None
        self.retry_at = 0

    def close(self):
        self.closed = True
        self.cancel()
        try:
            queued = self.queue.get_nowait()
            if queued:
                queued[0][2].cancel()
        except queue.Empty:
            pass
        self.queue.put_nowait(None)
