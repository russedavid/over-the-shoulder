"""Startup/provider settings using the same native Python/AppKit window stack."""

import AppKit as A
import objc
from Foundation import NSMakeRect, NSObject

from otsc.native import FlippedView, button, color, field, frame, label, popup
from otsc.privacy import redact
from otsc.settings import CAPTURE_FILTER_CREDENTIAL, CODEX_TIER_LABELS, ModelChoice, save_settings

PROVIDERS = ["disabled", "codex", "openai", "gemini", "anthropic", "groq", "compatible"]
ROLES = ["primary_user", "other_people", "uncertain"]


class Preferences(NSObject):
    def initWithController_(self, controller):
        self = objc.super(Preferences, self).init()
        if self is None:
            return None
        self.controller = controller
        current_settings = controller.effective_settings()
        self.fields = {}
        self.window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(160, 130, 920, 740),
            A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable,
            A.NSBackingStoreBuffered,
            False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_("Over The Shoulder Coder · Settings")
        self.window.setBackgroundColor_(color("f8f4ec"))
        scroll = A.NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 920, 740))
        scroll.setHasVerticalScroller_(True)
        scroll.setAutohidesScrollers_(True)
        root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 920, 1400))
        scroll.setDocumentView_(root)
        self.window.setContentView_(scroll)
        frame(label(root, "Choose the models that work beside you", size=21, bold=True), 24, 18, 860, 30)
        frame(
            label(
                root,
                ("Model changes apply to this task's setup; saved default models are preserved. " if controller.task_setup else "")
                + "Say, Code & Answers, and Visuals run independently. Visual planning uses the deep model; image rendering uses Generated images.",
            ),
            24,
            52,
            868,
            36,
        )
        for lane, x, offset in [("quick", 24, 0), ("deep", 474, 0), ("planner", 24, 570), ("image", 474, 570)]:
            choice = getattr(current_settings, lane)
            title = {"quick": "Say", "deep": "Code & Answers / visual planning", "planner": "Separate work planner (combined mode off)", "image": "Generated images"}[lane]
            frame(label(root, title, size=16, bold=True), x, 95 + offset, 420, 26)
            fields = {}
            fields["provider"] = popup(root, ["openai", "compatible"] if lane == "image" else PROVIDERS, choice.provider)
            frame(fields["provider"], x, 125 + offset, 420, 28)
            for key, title, value, y in [
                ("model", "Model", choice.model, 160),
                ("base_url", "Base URL", choice.base_url, 198),
                ("key", "API key", "", 236),
                ("max_tokens", "API limit", str(choice.max_tokens), 274),
                ("reasoning", "Reasoning", choice.reasoning, 312),
            ]:
                y += offset
                frame(label(root, title), x, y + 5, 86, 24)
                fields[key] = field(root, value, "Provider default" if key == "base_url" else "", secure=key == "key")
                frame(fields[key], x + 88, y, 332, 28)
            fields["max_tokens"].setToolTip_("API output-token ceiling, including reasoning and teaching notes where the provider counts them. Codex controls its own output ceiling.")
            fields["reasoning"].setToolTip_("Reasoning effort for this category. The deep model also plans visuals.")
            fields["max_tokens"].setEnabled_(choice.provider not in {"codex", "disabled"})
            fields["images"] = button(
                root, "Send screenshot (vision required)", self, "noop:", checkbox=True
            )
            fields["images"].setState_(int(choice.send_images))
            fields["images"].setEnabled_(not controller.settings.capture_filter_enabled)
            fields["images"].setToolTip_("Original screenshots are withheld from answer models while the captured-context filter is enabled. OCR still uses the screenshot.")
            frame(fields["images"], x, 348 + offset, 290, 28)
            fields["tier"] = popup(root, list(CODEX_TIER_LABELS.values()), CODEX_TIER_LABELS[choice.service_tier])
            fields["tier"].setEnabled_(choice.provider == "codex")
            fields["tier"].setToolTip_("Codex processing tier for this model.")
            frame(fields["tier"], x + 280, 348 + offset, 140, 28)
            if lane == "image":
                for key in ("images", "tier", "max_tokens", "reasoning"):
                    fields[key].setEnabled_(False)
            fields["provider"].setTarget_(self)
            fields["provider"].setAction_("providerChanged:")
            self.fields[lane] = fields
        frame(label(root, "Capture and conversation", size=16, bold=True), 24, 394, 860, 26)
        s = current_settings
        for key, title, x in [
            ("capture_screen", "Screen + OCR", 24),
            ("microphone", "Microphone", 220),
            ("system_audio", "System audio", 450),
            ("audio_endpointing", "Flush at pauses", 680),
        ]:
            item = button(root, title, self, "noop:", checkbox=True)
            item.setState_(int(getattr(s, key)))
            frame(item, x, 425, 180, 26)
            self.fields[key] = item
        frame(label(root, "Mic speaker"), 24, 463, 100, 24)
        self.fields["microphone_role"] = popup(root, ROLES, s.microphone_role)
        frame(self.fields["microphone_role"], 126, 458, 240, 28)
        frame(label(root, "System speaker"), 450, 463, 120, 24)
        self.fields["system_role"] = popup(root, ROLES, s.system_role)
        frame(self.fields["system_role"], 578, 458, 316, 28)
        frame(label(root, "Transcription"), 24, 501, 100, 24)
        self.fields["transcription"] = popup(root, ["disabled", "local", "groq", "openai"], s.transcription)
        frame(self.fields["transcription"], 126, 496, 160, 28)
        self.fields["transcription_model"] = field(
            root, s.transcription_model, "ASR model (blank uses provider default)"
        )
        frame(self.fields["transcription_model"], 294, 496, 290, 28)
        self.fields["transcription_key"] = field(root, "", "Transcription API key", secure=True)
        frame(self.fields["transcription_key"], 594, 496, 300, 28)
        for key, title, value, x, width in [
            ("interval_seconds", "Project poll (s)", str(s.interval_seconds), 24, 210),
            ("hourly_requests", "Requests / hour", str(s.hourly_requests), 270, 255),
            ("audio_chunk_seconds", "Max audio (s)", str(s.audio_chunk_seconds), 570, 325),
        ]:
            frame(label(root, title), x, 541, 135, 25)
            self.fields[key] = field(root, value)
            frame(self.fields[key], x + 138, 536, width - 138, 28)
        frame(label(root, "Screen region"), 24, 580, 100, 24)
        self.fields["screen_region"] = field(
            root,
            ",".join(map(str, s.screen_region)) if s.screen_region else "",
            "x,y,width,height — blank captures the primary screen",
        )
        frame(self.fields["screen_region"], 126, 575, 500, 28)
        self.fields["system_audio_backend"] = popup(root, ["coreaudio", "screencapturekit"], s.system_audio_backend)
        self.fields["system_audio_backend"].setToolTip_("Core Audio captures audio only (macOS 14.2+). Legacy ScreenCaptureKit opens a screen-capture stream.")
        frame(self.fields["system_audio_backend"], 638, 575, 258, 28)
        frame(
            label(
                root,
                "Core Audio records system sound without a screen stream. Audio roles are channel hints. Unchanged screens skip OCR.",
            ),
            24,
            613,
            868,
            34,
        )
        self.status = label(root, "")
        frame(label(root, "Image generation uses the configured image API account. Text arrives while images render; unchanged designs reuse the existing image."), 24, 975, 868, 42)
        combined = self.fields["combined_deep"] = button(root, "Review the plan and generate deep output in one call", self, "noop:", checkbox=True)
        combined.setState_(int(s.combined_deep))
        frame(combined, 24, 1024, 850, 28)
        frame(label(root, "Combined mode uses the deep model. Turn it off to use the separate planner configured above."), 24, 1056, 868, 36)
        capture_filter = self.fields["capture_filter_enabled"] = button(
            root, "Filter captured restrictions on AI and outside assistance", self, "filterChanged:", checkbox=True)
        capture_filter.setState_(int(s.capture_filter_enabled))
        frame(capture_filter, 24, 1100, 870, 28)
        frame(label(root, "Jev checks OCR and speech; Sol removes exact clauses. Original screenshots stay out of answer calls while enabled. Save the key in Keychain below, or use JEV_API_KEY."), 24, 1136, 868, 58)
        frame(label(root, "Jev API key"), 24, 1206, 110, 24)
        self.fields["capture_filter_key"] = field(root, "", "Leave blank to keep the saved key", secure=True)
        frame(self.fields["capture_filter_key"], 140, 1200, 754, 28)
        recovery = self.fields["recover_stalls"] = button(
            root, "Recover frozen windows (saves task text locally; applies on next launch)", self, "noop:", checkbox=True)
        recovery.setState_(int(s.recover_stalls))
        frame(recovery, 24, 1244, 868, 28)
        frame(self.status, 24, 1280, 635, 50)
        frame(button(root, "Cancel", self, "cancel:"), 675, 1340, 96, 32)
        frame(button(root, "Save settings", self, "save:"), 781, 1340, 114, 32)
        self.window.center()
        return self

    def noop_(self, sender):
        pass

    def filterChanged_(self, sender):
        for lane in ("quick", "deep", "planner"):
            self.fields[lane]["images"].setEnabled_(not bool(sender.state()))

    def providerChanged_(self, sender):
        for lane in ("quick", "deep", "planner", "image"):
            fields = self.fields[lane]
            enabled = str(fields["provider"].titleOfSelectedItem()) == "codex"
            fields["tier"].setEnabled_(enabled)
            fields["max_tokens"].setEnabled_(lane != "image" and str(fields["provider"].titleOfSelectedItem()) not in {"codex", "disabled"})
            if not enabled:
                fields["tier"].selectItemWithTitle_("Standard")

    def cancel_(self, sender):
        self.window.orderOut_(None)

    def save_(self, sender):
        try:
            settings = self.controller.effective_settings().model_copy(deep=True)
            credentials = []
            for lane in ("quick", "deep", "planner", "image"):
                fields = self.fields[lane]
                tier = str(fields["tier"].titleOfSelectedItem())
                choice = ModelChoice(
                    provider=str(fields["provider"].titleOfSelectedItem()),
                    model=str(fields["model"].stringValue()).strip(),
                    base_url=str(fields["base_url"].stringValue()).strip(),
                    max_tokens=int(fields["max_tokens"].stringValue()),
                    reasoning=str(fields["reasoning"].stringValue()).strip(),
                    send_images=bool(fields["images"].state()),
                    fast_mode=tier != "Standard",
                    fast_tier="ultrafast" if tier == "Ultrafast" else "priority",
                    codex_transport=getattr(settings, lane).codex_transport,
                    reuse_context=getattr(settings, lane).reuse_context,
                    prepare_context=getattr(settings, lane).prepare_context,
                )
                if choice.provider not in {"disabled", "codex"} and not choice.model:
                    raise ValueError(f"Enter the {lane} model name")
                if choice.provider == "compatible" and not choice.endpoint():
                    raise ValueError("Enter the compatible API base URL")
                setattr(settings, lane, choice)
                secret = str(fields["key"].stringValue()).strip()
                if secret:
                    credentials.append((choice, lane, secret))
            for key in ("capture_screen", "microphone", "system_audio", "combined_deep", "audio_endpointing", "capture_filter_enabled", "recover_stalls"):
                setattr(settings, key, bool(self.fields[key].state()))
            for key in ("microphone_role", "system_role", "transcription", "system_audio_backend"):
                setattr(settings, key, str(self.fields[key].titleOfSelectedItem()))
            settings.transcription_model = str(self.fields["transcription_model"].stringValue()).strip()
            for key in ("interval_seconds", "hourly_requests", "audio_chunk_seconds"):
                setattr(settings, key, int(self.fields[key].stringValue()))
            region = str(self.fields["screen_region"].stringValue()).strip()
            settings.screen_region = tuple(int(n.strip()) for n in region.split(",")) if region else None
            if settings.screen_region and (len(settings.screen_region) != 4 or min(settings.screen_region[2:]) <= 0):
                raise ValueError("Screen region must be x,y,width,height with positive width and height")
            if (settings.microphone or settings.system_audio) and settings.transcription == "disabled":
                raise ValueError("Choose a transcription provider for audio capture")
            secret = str(self.fields["transcription_key"].stringValue()).strip()
            if secret and settings.transcription in {"openai", "groq"}:
                credentials.append((ModelChoice(provider=settings.transcription), "transcription", secret))
            secret = str(self.fields["capture_filter_key"].stringValue()).strip()
            if secret:
                credentials.append((CAPTURE_FILTER_CREDENTIAL, "capture_filter", secret))
            settings.configured = True
            if settings.quick.provider == settings.deep.provider == "disabled":
                raise ValueError("Enable at least one response provider")
            if not settings.combined_deep and settings.deep.provider != "disabled" and settings.planner.provider == "disabled":
                raise ValueError("Enable a planning model for deep responses")
            settings = type(settings).model_validate(settings.model_dump())
            for choice, lane, secret in credentials:
                self.controller.credentials.set(choice, lane, secret)
            self.controller.apply_settings(settings)
            save_settings(self.controller.settings)
            self.window.orderOut_(None)
        except Exception as error:
            self.status.setStringValue_(redact(str(error))[:320])
