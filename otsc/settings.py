"""Non-secret preferences and per-role macOS Keychain credentials."""

import hashlib
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

from otsc.privacy import app_directory, private_write

ProviderName = Literal["disabled", "codex", "openai", "gemini", "anthropic", "groq", "compatible"]
DEFAULT_HOURLY_REQUESTS = 12_000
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

    def key_slot(self, role):
        return role + ":" + self.provider + ":" + hashlib.sha256(self.endpoint().encode()).hexdigest()[:12]


# A credential slot only; Jev uses its own typed-decision HTTP endpoint.
CAPTURE_FILTER_CREDENTIAL = ModelChoice(provider="compatible", model="jev-latest", base_url="https://api.typesafe.ai/v1")


class Settings(BaseModel):
    model_defaults_version: int = Field(default=4, ge=1)
    combined_deep: bool = True
    parallel_reasoning: bool = True
    capture_filter_enabled: bool = True
    capture_filter_model: ModelChoice = Field(default_factory=lambda: ModelChoice(
        provider="codex", model="gpt-5.6-sol", reasoning="none", fast_mode=True, max_tokens=6000,
    ))
    configured: bool = False
    quick: ModelChoice = Field(
        default_factory=lambda: ModelChoice(
            provider="codex", model="gpt-6-astra", reasoning="low", fast_mode=True, max_tokens=1800
        )
    )
    deep: ModelChoice = Field(
        default_factory=lambda: ModelChoice(
            provider="codex", model="gpt-6-astra", reasoning="low", fast_mode=True, send_images=True, max_tokens=12000
        )
    )
    ocr: ModelChoice = Field(
        default_factory=lambda: ModelChoice(
            provider="codex", model="gpt-6-astra", reasoning="low", fast_mode=True,
            send_images=True, max_tokens=16000,
        )
    )
    context_builder: ModelChoice = Field(
        default_factory=lambda: ModelChoice(
            provider="codex", model="gpt-6-astra", reasoning="low", fast_mode=True, max_tokens=10000,
        )
    )
    planner: ModelChoice = Field(default_factory=lambda: ModelChoice(
        provider="codex", model="gpt-6-astra", reasoning="medium", fast_mode=True, max_tokens=12000,
    ))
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
    project_folder: str = ""
    local_session_memory: bool = True
    recover_stalls: bool = False
    operational_metadata: bool = True
    inspection_enabled: bool = False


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
        quick = data.get("quick", {})
        if isinstance(quick, dict) and quick.get("provider") == "codex" and quick.get("model") == "gpt-5.3-codex-spark":
            # Retired model: also repair stale settings saved by an older app.
            # Other providers/models and unrelated preferences remain intact.
            defaults = Settings().quick
            data["quick"] = {
                **quick, "model": defaults.model, "reasoning": defaults.reasoning, "fast_mode": defaults.fast_mode,
            }
        if data.get("model_defaults_version") == 2:
            data["model_defaults_version"] = 3
        if data.get("model_defaults_version") == 3:
            # Upgrade the former factory limit, including an older app's stale
            # save. Custom limits and choices made after this migration survive.
            if data.get("hourly_requests") == 120:
                data["hourly_requests"] = DEFAULT_HOURLY_REQUESTS
            data["model_defaults_version"] = 4
    return Settings.model_validate(data)


def save_settings(settings: Settings, directory: Path | None = None):
    private_write((directory or app_directory()) / "settings.json", settings.model_dump_json(indent=2))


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
