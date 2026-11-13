"""Named task context and generation settings, shared by live work and practice."""

import json
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from otsc.models import Record
from otsc.privacy import app_directory, atomic_private_write
from otsc.settings import MODEL_DEFAULTS_VERSION, ModelChoice, upgrade_previous_model
from otsc.telemetry import digest

MODEL_ROLES = ("quick", "deep", "planner", "context_builder", "image")
GENERATION_FLAGS = ("parallel_reasoning", "combined_deep", "inspection_enabled")


def default_practice_goal():
    return "Help with the current prompt and observed workspace."


class FastModel(Record):
    provider: Literal["codex"] = "codex"
    model: str = Field(default="gpt-6.1-terra", min_length=1, max_length=200)
    base_url: Literal[""] = ""
    reasoning: str = Field(default="low", max_length=40)
    fast_mode: bool = True
    fast_tier: Literal["priority", "ultrafast"] = Field(default="priority", exclude_if=lambda value: value == "priority")


class TaskSetup(Record):
    model_defaults_version: int = Field(default=MODEL_DEFAULTS_VERSION, ge=1)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    title: str = Field(min_length=1, max_length=180)
    goal: str = Field(max_length=200_000)
    models: dict[Literal["quick", "deep", "planner", "context_builder", "image"], ModelChoice] = Field(default_factory=dict)
    parallel_reasoning: bool | None = None
    combined_deep: bool | None = None
    inspection_enabled: bool | None = None
    fast_model: FastModel | None = None
    source_run: str = Field(default="", max_length=3000)
    context_hash: str = ""
    configuration_hash: str = ""
    prompt_hash: str = ""
    schema_hash: str = ""
    verified_code_hash: str = ""
    verification_report: str = Field(default="", max_length=3000)

    @model_validator(mode="after")
    def validate_hashes(self):
        for value in (self.context_hash, self.configuration_hash, self.prompt_hash, self.schema_hash, self.verified_code_hash):
            if value and (len(value) != 64 or any(c not in "0123456789abcdef" for c in value)):
                raise ValueError("Invalid setup fingerprint")
        return self

    def configuration(self):
        return {"models": {k: v.model_dump(mode="json") for k, v in self.models.items()},
                "parallel_reasoning": self.parallel_reasoning, "combined_deep": self.combined_deep,
                "inspection_enabled": self.inspection_enabled,
                "fast_model": self.fast_model.model_dump() if self.fast_model else None}

    def apply(self, defaults):
        updates = {k: v.model_copy(deep=True) for k, v in self.models.items()}
        updates.update({key: getattr(self, key) for key in GENERATION_FLAGS if getattr(self, key) is not None})
        return defaults.model_copy(update=updates, deep=True)

    @classmethod
    def from_saved(cls, value):
        if isinstance(value, dict) and "model_defaults_version" not in value:
            value = {**value, "model_defaults_version": 5}
        return cls.model_validate(value)

    def for_live(self):
        """Upgrade old defaults for active use. Recorded benchmark fingerprints remain available."""
        paired = self.parallel_reasoning or self.fast_model is not None
        if not paired and self.model_defaults_version >= MODEL_DEFAULTS_VERSION:
            return self.model_copy(deep=True)
        version = min(self.model_defaults_version, 4) if paired else self.model_defaults_version
        updates = {"model_defaults_version": MODEL_DEFAULTS_VERSION, "models": {
            role: upgrade_previous_model(choice, version=version) for role, choice in self.models.items()}}
        if paired:
            updates.update(parallel_reasoning=False, fast_model=None)
        return self.model_copy(update=updates, deep=True)

    def with_settings(self, settings):
        """Customize this task without changing the saved catalog or global models."""
        return self.model_copy(update={
            "models": {key: getattr(settings, key).model_copy(deep=True) for key in MODEL_ROLES},
            **{key: getattr(settings, key) for key in GENERATION_FLAGS},
        }, deep=True)

    def differences(self, goal, product):
        changes = []
        if goal != self.goal.strip() or (self.context_hash and digest(self.goal) != self.context_hash):
            changes.append("context")
        if self.configuration_hash and digest(self.configuration()) != self.configuration_hash:
            changes.append("model settings")
        if self.prompt_hash and product.get("prompt_hash") != self.prompt_hash:
            changes.append("shared instructions")
        if self.schema_hash and product.get("schema_hash") != self.schema_hash:
            changes.append("output contract")
        if self.verified_code_hash and product.get("code_hash") != self.verified_code_hash:
            changes.append("shared implementation")
        return changes


def setup_directory():
    return app_directory() / "task-setups"


def load_setups(directory=None, *, errors=None):
    result = [TaskSetup(id="general", title="General assistance", goal="")]
    folder = Path(directory) if directory else setup_directory()
    seen = {item.id for item in result}
    for path in sorted(folder.glob("*.json")):
        try:
            if path.is_symlink() or path.stat().st_size > 2_000_000:
                raise ValueError("Unsupported setup file")
            item = TaskSetup.from_saved(json.loads(path.read_text()))
            if item.id in seen:
                raise ValueError("Duplicate setup ID")
            if item.context_hash and digest(item.goal) != item.context_hash:
                raise ValueError("Setup context differs from its recorded fingerprint")
            seen.add(item.id)
            result.append(item)
        except (OSError, ValueError) as error:
            if errors is not None:
                errors.append(f"{path.name}: {error}")
    return result


def setup_from_benchmark(directory, *, identity, title):
    """Import exact context/configuration only; never future turns or reference answers."""
    root = Path(directory)
    manifest = json.loads((root / "manifest.json").read_text())
    goal = (root / "context.txt").read_text()
    if digest(goal) != manifest.get("context_hash"):
        raise ValueError("Benchmark context does not match its manifest")
    models = manifest["models"]
    if set(MODEL_ROLES) - models.keys():
        raise ValueError("Benchmark is missing generation model settings")
    # These full-session manifests recorded the preferred choices; the actual
    # fast request is also retained in calls, so verify rather than guess it.
    candidates = []
    for path in sorted((root / "calls").glob("*.json")) if manifest["parallel_reasoning"] else ():
        value = json.loads(path.read_text())
        if value.get("lane") in {"quick", "deep"}:
            keys = FastModel.model_fields
            actual = {k: v for k, v in value["model"].items() if k in keys}
            preferred = {k: v for k, v in models[value["lane"]].items() if k in keys}
            if actual != preferred:
                candidates.append(actual)
    if manifest["parallel_reasoning"] and not candidates:
        raise ValueError("Benchmark has no recorded parallel draft model")
    if len({digest(c) for c in candidates}) > 1:
        raise ValueError("Benchmark contains different draft-model configurations")
    product = manifest["product"]
    setup = TaskSetup(id=identity, title=title, goal=goal,
                      models={key: ModelChoice.model_validate(models[key]) for key in MODEL_ROLES},
                      parallel_reasoning=manifest["parallel_reasoning"], combined_deep=manifest["combined_deep"],
                      inspection_enabled=manifest.get("inspection_enabled"),
                      fast_model=FastModel.model_validate(candidates[0]) if candidates else None,
                      source_run=str(root.resolve()), context_hash=digest(goal),
                      prompt_hash=product["prompt_hash"], schema_hash=product["schema_hash"])
    setup.configuration_hash = digest(setup.configuration())
    return setup


def save_setup(setup, directory=None):
    folder = Path(directory) if directory else setup_directory()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (setup.id + ".json")
    atomic_private_write(path, setup.model_dump_json(indent=2))
    return path
