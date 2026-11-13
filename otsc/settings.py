"""Non-secret preferences and per-role macOS Keychain credentials."""

import hashlib
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

from otsc.privacy import app_directory, atomic_private_write

ProviderName = Literal["disabled", "codex", "openai", "gemini", "anthropic", "groq", "compatible"]
DEFAULT_HOURLY_REQUESTS = 12_000
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_CODEX_EFFORT = "medium"
DEFAULT_CODEX_TIER = "priority"
MODEL_DEFAULTS_VERSION = 6
CODEX_ROLES = ("quick", "deep", "planner", "context_builder", "ocr", "capture_filter_model")
CODEX_TIER_LABELS = {"default": "Standard", "priority": "Fast", "ultrafast": "Ultrafast"}
BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "anthropic": "https://api.anthropic.com/v1",
    "groq": "https://api.groq.com/openai/v1",
}
KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "groq": "GROQ_API_KEY",
    "compatible": "OTSC_COMPATIBLE_API_KEY",
}


class ModelChoice(BaseModel):
    provider: ProviderName = "disabled"
    model: str = ""
    base_url: str = ""
    send_images: bool = False
    max_tokens: int = Field(default=2000, ge=256, le=16000)
    reasoning: str = ""
    fast_mode: bool = False
    fast_tier: Literal["priority", "ultrafast"] = Field(default="priority", exclude_if=lambda value: value == "priority")
    codex_transport: Literal["app-server", "exec"] = "app-server"
    reuse_context: bool = True
    prepare_context: bool = True

    @model_validator(mode="after")
    def validate_endpoint(self):
        if self.fast_mode and self.provider != "codex":
            raise ValueError("This Fast setting is supported by the Codex provider")
        if self.base_url:
            parsed = urlsplit(self.base_url)
            if parsed.username or parsed.password:
                raise ValueError("Keep credentials in Keychain, not in an endpoint URL")
            if parsed.query or parsed.fragment:
                raise ValueError("Use an API base URL without query parameters or a fragment")
            if parsed.scheme != "https" and not (
                parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            ):
                raise ValueError("Use HTTPS, or HTTP for a local model endpoint")
        return self

    def endpoint(self):
        return (self.base_url or BASE_URLS.get(self.provider, "")).rstrip("/")

    @property
    def service_tier(self):
        return self.fast_tier if self.fast_mode else "default"

    def key_slot(self, role):
        return role + ":" + self.provider + ":" + hashlib.sha256(self.endpoint().encode()).hexdigest()[:12]


# A credential slot only; Jev uses its own typed-decision HTTP endpoint.
CAPTURE_FILTER_CREDENTIAL = ModelChoice(provider="compatible", model="jev-latest", base_url="https://api.typesafe.ai/v1")


def default_codex_model(max_tokens=2000, *, send_images=False):
    return ModelChoice(provider="codex", model=DEFAULT_CODEX_MODEL, reasoning=DEFAULT_CODEX_EFFORT,
                       fast_mode=True, fast_tier=DEFAULT_CODEX_TIER, max_tokens=max_tokens, send_images=send_images)


def upgrade_previous_model(choice, *, version=4):
    previous = {("gpt-6-astra", "low"), ("gpt-6-astra", "medium"), ("gpt-6.1-terra", "low"),
                ("gpt-5.6-sol", "none"), ("gpt-6-luna", "none")}
    legacy = version <= 4 and (choice.model == "gpt-5.3-codex-spark" or
                               choice.fast_mode and (choice.model, choice.reasoning) in previous)
    old_sol = version <= 5 and (choice.model, choice.reasoning, choice.service_tier) == ("gpt-6.2-sol", "high", "ultrafast")
    if choice.provider == "codex" and (legacy or old_sol):
        return choice.model_copy(update={"model": DEFAULT_CODEX_MODEL, "reasoning": DEFAULT_CODEX_EFFORT,
                                         "fast_mode": True, "fast_tier": DEFAULT_CODEX_TIER})
    return choice


class Settings(BaseModel):
    model_defaults_version: int = Field(default=MODEL_DEFAULTS_VERSION, ge=1)
    practice_standard_speed: bool = True
    combined_deep: bool = True
    parallel_reasoning: bool = False
    capture_filter_enabled: bool = True
    capture_filter_model: ModelChoice = Field(default_factory=lambda: default_codex_model(6000))
    configured: bool = False
    quick: ModelChoice = Field(default_factory=lambda: default_codex_model(1800))
    deep: ModelChoice = Field(default_factory=lambda: default_codex_model(12000, send_images=True))
    ocr: ModelChoice = Field(default_factory=lambda: default_codex_model(16000, send_images=True))
    context_builder: ModelChoice = Field(default_factory=lambda: default_codex_model(10000))
    planner: ModelChoice = Field(default_factory=lambda: default_codex_model(12000))
    image: ModelChoice = Field(default_factory=lambda: ModelChoice(provider="openai", model="gpt-image-2.6-sunburst"))
    transcription: Literal["disabled", "local", "groq", "openai"] = "disabled"
    transcription_model: str = ""
    local_asr_model: str = "mlx-community/parakeet-tdt-0.6b-v3"
    capture_screen: bool = True
    microphone: bool = False
    system_audio: bool = False
    system_audio_backend: Literal["coreaudio", "screencapturekit"] = "coreaudio"
    microphone_device: int | None = None
    microphone_role: Literal["primary_user", "other_people", "uncertain"] = "primary_user"
    system_role: Literal["primary_user", "other_people", "uncertain"] = "other_people"
    interval_seconds: int = Field(default=30, ge=5, le=300)
    audio_chunk_seconds: int = Field(default=5, ge=2, le=20)
    audio_endpointing: bool = True
    unchanged_screen_poll_seconds: float = Field(default=.5, ge=.2, le=10)
    hourly_requests: int = Field(default=DEFAULT_HOURLY_REQUESTS, ge=1)
    screen_region: tuple[int, int, int, int] | None = None
    window_bounds: tuple[int, int, int, int] = (120, 100, 1050, 800)
    say_window_bounds: tuple[int, int, int, int] = (180, 140, 1024, 600)
    say_window_visible: bool = True
    goal: str = ""
    active_task_setup: dict | None = None
    project_folder: str = ""
    local_session_memory: bool = True
    recover_stalls: bool = False
    operational_metadata: bool = True
    inspection_enabled: bool = False

    def practice_models(self):
        if not self.practice_standard_speed:
            return self
        updates = {}
        for role in CODEX_ROLES:
            model = getattr(self, role)
            if model.provider == "codex" and model.fast_mode:
                updates[role] = model.model_copy(update={"fast_mode": False})
        return self.model_copy(update=updates)


def load_settings(directory: Path | None = None) -> Settings:
    path = (directory or app_directory()) / "settings.json"
    if not path.exists():
        return Settings()
    data = json.loads(path.read_text())
    if isinstance(data, dict) and "model_defaults_version" not in data:
        deep = data.get("deep", {})
        previous_default = {"provider": "codex", "model": "gpt-5.5", "reasoning": "low"}
        if isinstance(deep, dict) and all(deep.get(k) == v for k, v in previous_default.items()):
            # An older running app may save its old defaults again when it exits.
            # Upgrade that known profile on next launch; preserve custom choices.
            data["deep"] = {**deep, "model": "gpt-6-astra", "reasoning": "medium"}
        data["model_defaults_version"] = 1
    if isinstance(data, dict) and data.get("model_defaults_version") == 1:
        deep = data.get("deep", {})
        prior = {"provider": "codex", "model": "gpt-6-astra", "reasoning": "medium"}
        if isinstance(deep, dict) and all(deep.get(k) == v for k, v in prior.items()) and "fast_mode" not in deep:
            data["deep"] = {**deep, "fast_mode": True}
        data["model_defaults_version"] = 2
    if isinstance(data, dict):
        if data.get("model_defaults_version") == 2:
            data["model_defaults_version"] = 3
        if data.get("model_defaults_version") == 3:
            # Upgrade the former factory limit, including an older app's stale
            # save. Custom limits and choices made after this migration survive.
            if data.get("hourly_requests") == 120:
                data["hourly_requests"] = DEFAULT_HOURLY_REQUESTS
            data["model_defaults_version"] = 4
        version = data.get("model_defaults_version")
        if version in (4, 5):
            for role in CODEX_ROLES:
                if role in data:
                    data[role] = upgrade_previous_model(ModelChoice.model_validate(data[role]), version=version).model_dump()
            if version == 4:
                data["parallel_reasoning"] = False
            data["model_defaults_version"] = MODEL_DEFAULTS_VERSION
    return Settings.model_validate(data)


def save_settings(settings: Settings, directory: Path | None = None):
    atomic_private_write((directory or app_directory()) / "settings.json", settings.model_dump_json(indent=2))


class Credentials:
    service = "OverTheShoulderCoder"

    def get(self, choice: ModelChoice, role: str, *, env_key=None) -> str:
        # An explicitly named environment credential overrides a saved key.
        if env_key:
            value = os.getenv(env_key, "").strip()
            if value:
                return value
        try:
            import Security

            query = {
                Security.kSecClass: Security.kSecClassGenericPassword,
                Security.kSecAttrService: self.service,
                Security.kSecAttrAccount: choice.key_slot(role),
                Security.kSecReturnData: True,
                Security.kSecMatchLimit: Security.kSecMatchLimitOne,
            }
            status, data = Security.SecItemCopyMatching(query, None)
            if status == 0 and data is not None:
                return bytes(data).decode()
        except ImportError:
            pass
        value = os.getenv(env_key or KEY_ENV.get(choice.provider, "OTSC_NO_KEY"), "")
        if choice.provider == "gemini" and not value:
            value = os.getenv("GOOGLE_API_KEY", "")
        return value

    def set(self, choice: ModelChoice, role: str, secret: str):
        import Security

        query = {
            Security.kSecClass: Security.kSecClassGenericPassword,
            Security.kSecAttrService: self.service,
            Security.kSecAttrAccount: choice.key_slot(role),
        }
        if not secret:
            status = Security.SecItemDelete(query)
            if status not in (0, -25300):
                raise RuntimeError(f"Keychain could not remove this credential ({status})")
            return
        value = {Security.kSecValueData: secret.encode()}
        status = Security.SecItemUpdate(query, value)
        if status == -25300:
            outcome = Security.SecItemAdd({**query, **value}, None)
            status = outcome[0] if isinstance(outcome, tuple) else outcome
        if status != 0:
            raise RuntimeError(f"Keychain could not save this credential ({status})")


def settings_summary(settings: Settings) -> str:
    return json.dumps(settings.model_dump(), ensure_ascii=False, indent=2)
