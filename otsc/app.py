"""A single native AppKit application, with retained views and background workers."""

import json
import math
import queue
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

import AppKit as A
import objc
from Foundation import NSMakeRect, NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer
from PyObjCTools import AppHelper

from otsc.capture import AudioCapture, ScreenCapture, UnchangedScreen
from otsc.capture_filter import VERSION as CAPTURE_FILTER_VERSION
from otsc.capture_filter import CaptureFilter, quarantine_legacy_context
from otsc.capture_frame import CaptureFrame
from otsc.code_rendering import artifact_document, commented_code, draft_document, language_info
from otsc.code_view import code_scroll
from otsc.context import (
    ContextStore,
    added_prose_text,
    has_question_or_directive,
    meaningful_prose_change,
    normalize_screen,
)
from otsc.context_builder import ContextBuilder
from otsc.demo import seed_demo
from otsc.diagram import diagram_layout, diagram_svg, edge_geometry
from otsc.diff_rendering import CodeDocument, CodeRow
from otsc.images import ImageCoordinator, image_path, resolve_image, update_image_memory
from otsc.midi import MidiInput
from otsc.native import (
    FlippedView,
    OutputTypeButton,
    button,
    clean_inline_markdown,
    color,
    field,
    format_readable_tables,
    frame,
    label,
    popup,
    retain_text,
    scroll_text,
    set_overlay_appearance,
)
from otsc.output_browser import (
    CONTEXT,
    DETAILS,
    EVENTS,
    FILES,
    GUIDANCE,
    LIVE_DEBUG,
    REPLIES,
    artifact_key,
)
from otsc.output_categories import CATEGORY_KEYS, SAY, VISUAL, WORK
from otsc.output_categories import CategoryBrowser as OutputBrowser
from otsc.output_history import OutputHistory
from otsc.parallel_assistance import CategoryCoordinator
from otsc.perception import read_screen
from otsc.practice import PracticeLog, PracticeState, load_decks, practice_directory
from otsc.preferences import Preferences
from otsc.preparation import ContextPreparer
from otsc.privacy import private_write, redact
from otsc.provider_status import reset_provider_failures
from otsc.providers import provider_for, reset_provider_contexts
from otsc.say_window import SayWindow
from otsc.scheduler import Cancellation, Cancelled
from otsc.session_archive import SessionArchive
from otsc.sessions import checkpoint, load_session, restore_context, save_session
from otsc.settings import Credentials, Settings, load_settings, save_settings
from otsc.task_details import TaskDetails
from otsc.task_setup import GENERATION_FLAGS, MODEL_ROLES, TaskSetup, load_setups
from otsc.telemetry import Progress, TraceStore, digest, release_manifest
from otsc.window_state import ViewCheckpoint, capture_placement, restore_placement
from otsc.workspace import read_project


class DiagramView(FlippedView):
    def drawRect_(self, rect):
        color("fffdf9", alpha=getattr(self, "background_alpha", 1.0)).setFill()
        A.NSRectFillUsingOperation(self.bounds(), A.NSCompositingOperationCopy)
        artifact = getattr(self, "artifact", None)
        if not artifact:
            return
        boxes, height = diagram_layout(artifact, self.bounds().size.width)
        paragraph = A.NSMutableParagraphStyle.alloc().init()
        paragraph.setAlignment_(A.NSTextAlignmentCenter)
        attrs = {
            A.NSFontAttributeName: A.NSFont.systemFontOfSize_(14),
            A.NSForegroundColorAttributeName: color("30291f"),
            A.NSParagraphStyleAttributeName: paragraph,
        }
        for edge in artifact.edges:
            start, c1, c2, end, label_position = edge_geometry(edge, boxes)
            color("987454").setStroke()
            path = A.NSBezierPath.bezierPath()
            path.setLineWidth_(1.6)
            path.moveToPoint_(start)
            path.curveToPoint_controlPoint1_controlPoint2_(end, c1, c2)
            path.stroke()
            arrow = A.NSBezierPath.bezierPath()
            angle = math.atan2(end[1] - c2[1], end[0] - c2[0])
            arrow.moveToPoint_((end[0] - 8 * math.cos(angle - 0.5), end[1] - 8 * math.sin(angle - 0.5)))
            arrow.lineToPoint_(end)
            arrow.lineToPoint_((end[0] - 8 * math.cos(angle + 0.5), end[1] - 8 * math.sin(angle + 0.5)))
            arrow.stroke()
            A.NSString.stringWithString_(edge.label).drawInRect_withAttributes_(
                NSMakeRect(label_position[0] - 55, label_position[1], 110, 34),
                {**attrs, A.NSFontAttributeName: A.NSFont.systemFontOfSize_(11)},
            )
        for node in artifact.nodes:
            x, y, w, h = boxes[node.id]
            path = A.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), 10, 10)
            color("f2e9dc").setFill()
            path.fill()
            color("c6b59f").setStroke()
            path.stroke()
            A.NSString.stringWithString_(node.label).drawInRect_withAttributes_(
                NSMakeRect(x + 10, y + 16, w - 20, h - 20), attrs
            )
        A.NSString.stringWithString_(artifact.content).drawInRect_withAttributes_(
            NSMakeRect(20, height, self.bounds().size.width - 40, 220),
            {A.NSFontAttributeName: A.NSFont.systemFontOfSize_(14), A.NSForegroundColorAttributeName: color("30291f")},
        )


_BACKCHANNEL_PHRASES = frozenset({
    "yeah", "yep", "yes", "ok", "okay", "mm", "mm-hmm", "mmhmm", "mhm", "uh", "um", "uh-huh", "hmm", "huh",
    "right", "sure", "cool", "all right", "alright", "got it", "makes sense",
    "sounds good", "perfect", "great", "thanks", "thank you", "ha", "oh", "oh okay",
})


def _is_backchannel(text: str) -> bool:
    cleaned = " ".join("".join(ch if ch.isalnum() or ch in " -'" else " " for ch in text.casefold()).split())
    if not cleaned:
        return True
    if cleaned in _BACKCHANNEL_PHRASES:
        return True
    words = cleaned.split()
    return len(words) <= 3 and all(w in _BACKCHANNEL_PHRASES for w in words)


class Controller(NSObject):
    def initWithOptions_(self, options):
        self = objc.super(Controller, self).init()
        if self is None:
            return None
        self.options = options
        self.demo = bool(options.demo or options.design_demo or options.smoke_test)
        self.settings_error = ""
        try:
            self.settings = Settings() if self.demo else load_settings()
        except Exception as error:
            self.settings = Settings()
            self.settings_error = "Settings could not be loaded: " + redact(str(error))[:240]
        self.credentials = Credentials()
        self.task_setup = None
        self.setup_catalog_errors = []
        if self.settings.active_task_setup:
            try:
                self.task_setup = TaskSetup.from_saved(self.settings.active_task_setup).for_live()
            except ValueError:
                self.setup_catalog_errors.append("Saved task setup could not be restored; the task text is preserved.")
        self.task_setups = load_setups(errors=self.setup_catalog_errors)
        self.setup_product = release_manifest()
        self.session_archive = SessionArchive() if not self.demo and self.settings.local_session_memory else None
        self.context = ContextStore(observation_sink=self.store_observation)
        self.context.capture_filter_version = CAPTURE_FILTER_VERSION if self.settings.capture_filter_enabled else ""
        self.context.set_goal(self.settings.goal)
        self.context.set_repo(self.settings.project_folder)
        self.events = queue.Queue()
        self.trace = TraceStore(
            enabled=not self.demo and self.settings.operational_metadata,
            source=getattr(options, "trace_source", "interactive"),
        )
        self.coordinator = CategoryCoordinator(
            self.context, self.get_provider, hourly_limit=self.settings.hourly_requests, trace=self.trace,
            independent_quick=True, say_handoff_seconds=0.0 if self.demo else 5.5,
        )
        self.output_history = OutputHistory(on_append=self.store_output)
        self.visual_output = None
        self.browser = OutputBrowser()
        self.debug_mode = False
        self.main_inverted = False
        self.composer_open = False
        self.notice_text = ""
        self.delivery_diagnostics = deque(maxlen=100)
        self.code_render_error = ""
        self.type_buttons = {}
        self.image_worker = ImageCoordinator(self.events, lambda: self.effective_settings().image, self.credentials, trace=self.trace)
        self.history_choices = []
        self.context_builder = ContextBuilder(self.context, lambda: self.get_provider("context_builder"), trace=self.trace)
        self.capture_filter = None if self.demo else CaptureFilter(
            self.events, lambda: provider_for(self.runtime_settings().capture_filter_model, self.credentials), trace=self.trace)
        self.filter_restore_backlog = deque()
        self.context_build_pending = False
        self.auto_help_pending = False
        self.next_answer_attempt = 0
        self.auto_speech_last_at = 0.0
        self.auto_speech_burst_start = 0.0
        self.auto_speech_speaker = ""
        self.auto_speech_term = ""
        self.auto_speech_burst_text = ""
        self.last_other_speech_at = 0.0
        self.last_primary_speech_at = 0.0
        self.calm_auto_eligible_rev = -1
        self.calm_auto_eligible_since = 0.0
        self.calm_auto_triggered_rev = -1
        self.calm_auto_last_prose_screen = ""
        self.calm_auto_last_code = ""
        self.checkpoint_signature = None
        self.checkpoint_at = 0
        self.loaded_base_hashes = {}
        self.restored_artifact_keys = set()
        self.task_details_window = None
        self.practice = None
        self.practice_log = None
        self.practice_window = None
        self.practice_pending = None
        self.interviewer_token = None
        self.practice_last_click = -1.0
        self.say_window = None
        self.say_preview = None
        self.held_say_preview = None
        self.capture_selector = None
        self.screen = ScreenCapture()
        self.audio = None
        self.midi = None
        self.overlay_hidden = False
        self.window_sharing = False
        self.capture_hidden_for = ""
        self.capture_frame_pending = False
        self.voice_recording = False
        self.voice_started_audio = False
        self.stop_voice_after_help = False
        self.running = False
        self.capture_busy = False
        self.capture_generation = 0
        self.capture_id = ""
        self.capture_token = None
        self.capture_failures = 0
        self.capture_request_after = False
        self.pending_manual = False
        self.manual_help_pending = False
        self.awaiting_audio_flush = None
        self.manual_audio_filters = frozenset()
        self.buffered_context = []
        self.next_capture = 0
        self.selected_id = ""
        self.displayed_artifacts = []
        self.artifact_context = None
        self.work_preview = None
        self.held_work_preview = None
        self.displayed_work_preview = None
        self.preferences = None
        self.closed = False
        self.recovery_writer = None
        self.recovery_at = 0
        self.recovery_saving = False
        self.recovery_placement = None
        self.recovered_draft = None
        self.smoke_step = 0
        self.smoke_started = time.monotonic()
        self.make_window()
        self.refresh_setup_controls()
        self.say_window = SayWindow.alloc().initWithController_(self)
        self.set_say_window_visible(self.settings.say_window_visible)
        self.make_menu()
        if not self.demo:
            from otsc.recovery import RecoveryWriter

            self.recovery_writer = RecoveryWriter(getattr(options, "recovery_directory", None))
            self.remember_window()
        self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.04, self, "tick:", None, True
        )
        if self.demo:
            seed_demo(self.context, design=bool(options.design_demo))
            self.goal.setStringValue_(self.context.goal)
            self.status.setStringValue_("Synthetic demo · No API calls, microphone, or screen capture.")
            self.coordinator.request(manual=True)
        elif self.settings_error:
            self.status.setStringValue_(self.settings_error)
            self.notice_text = self.settings_error
            self.relayout()
        if getattr(options, "recover_session", False):
            from otsc.recovery import load_recovery

            try:
                self.restore_session(load_recovery(options.recovery_directory))
                self.notice_text = "Recovered after an interruption. Capture is paused. Press Start following when ready."
            except (OSError, ValueError):
                self.notice_text = "The previous process stopped before a complete checkpoint was saved. Capture is paused."
            self.relayout()
        if not options.smoke_test:
            self.window.makeKeyAndOrderFront_(None)
            A.NSApp.activateIgnoringOtherApps_(True)
            if not self.demo and not self.settings.configured:
                self.settings_(None)
        if not self.demo and not getattr(options, "disable_midi", False):
            self.midi = MidiInput(self.events)
            self.midi.start()
        if getattr(options, "practice", None) and not getattr(options, "recover_session", False):
            try:
                deck = next(d for d in load_decks() if d.id == options.practice)
                self.start_practice(deck)
                self.practice_(None)
            except (ValueError, StopIteration, OSError) as error:
                self.status.setStringValue_("Practice could not be opened: " + redact(str(error))[:200])
        elif getattr(options, "setup", None) and not getattr(options, "recover_session", False):
            try:
                setup = next(s for s in self.task_setups if s.id == options.setup)
                self.start_task_setup(setup)
            except (ValueError, StopIteration) as error:
                self.status.setStringValue_("Task setup could not be loaded: " + redact(str(error))[:200])
        self.configure_ui_watchdog()
        return self

    @objc.python_method
    def store_observation(self, session_id, observation):
        if self.session_archive and not self.demo and self.settings.local_session_memory:
            self.session_archive.observation(session_id, observation)
        if getattr(self, "practice_log", None):
            self.practice_log.observation(observation)

    @objc.python_method
    def store_output(self, output):
        if self.session_archive and not self.demo and self.settings.local_session_memory:
            self.session_archive.output(output)
        if getattr(self, "practice_log", None):
            self.practice_log.output(output)

    @objc.python_method
    def configure_session_storage(self):
        enabled = not self.demo and self.settings.local_session_memory
        if not enabled and self.session_archive:
            self.session_archive.close()
            self.session_archive = None
        elif enabled and self.session_archive is None:
            self.session_archive = SessionArchive()
            for observation in self.context.observations:
                self.store_observation(self.context.session_id, observation)
            for output in self.output_history.entries:
                self.store_output(output)

    @objc.python_method
    def configure_ui_watchdog(self):
        from otsc.ui_health import UIWatchdog

        if getattr(self, "ui_heartbeat_timer", None):
            self.ui_heartbeat_timer.invalidate()
        if getattr(self, "ui_watchdog", None):
            self.ui_watchdog.close()
        self.ui_watchdog = UIWatchdog(self.trace) if not self.demo and self.trace.enabled else None
        self.ui_heartbeat_timer = None
        if self.ui_watchdog or getattr(self, "recovery_writer", None) or getattr(getattr(self, "options", None), "recovery_fd", None) is not None:
            self.ui_heartbeat_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                .5, self, "uiHeartbeat:", None, True)
            NSRunLoop.mainRunLoop().addTimer_forMode_(self.ui_heartbeat_timer, NSRunLoopCommonModes)
            NSRunLoop.mainRunLoop().addTimer_forMode_(self.ui_heartbeat_timer, A.NSModalPanelRunLoopMode)

    def uiHeartbeat_(self, timer):
        if self.closed:
            return
        from otsc.recovery import send_heartbeat

        send_heartbeat(getattr(getattr(self, "options", None), "recovery_fd", None))
        if self.ui_watchdog:
            self.ui_watchdog.heartbeat()
        if getattr(self, "recovery_writer", None):
            self.remember_window()
            self.save_recovery_checkpoint()
            error = self.recovery_writer.error
            if error and error != getattr(self, "recovery_storage_error", ""):
                self.notice_text = "Recovery could not be saved. Check free disk space; the previous checkpoint has been kept."
                self.trace.record("checkpoint_error", error_type=error)
                self.relayout()
            self.recovery_storage_error = error

    @objc.python_method
    def effective_settings(self):
        setup = getattr(self, "task_setup", None)
        return setup.apply(self.settings) if setup else self.settings

    @objc.python_method
    def runtime_settings(self):
        settings = Controller.effective_settings(self)
        practice = getattr(self, "practice", None)
        return settings.practice_models() if practice and practice.active else settings

    @objc.python_method
    def get_provider(self, lane, preparing=False):
        if self.demo:
            from otsc.parallel_assistance import CategoryDemoProvider
            return CategoryDemoProvider()
        from otsc.parallel_reasoning import category_provider
        return category_provider(Controller.runtime_settings(self), self.credentials, lane,
                                 preparing=preparing, allow_parallel=False)

    @objc.python_method
    def refresh_setup_controls(self):
        if not hasattr(self, "setup_selector"):
            return
        setup = getattr(self, "task_setup", None)
        if setup:
            titles = [s.title for s in self.task_setups]
            if setup.title not in titles:
                self.task_setups.append(setup.model_copy(deep=True))
                self.setup_selector.addItemWithTitle_(setup.title)
                titles.append(setup.title)
            if setup.title in titles:
                self.setup_selector.selectItemAtIndex_(titles.index(setup.title))
            changes = setup.differences(self.context.goal, self.setup_product)
            detail = ("Changed: " + ", ".join(changes)) if changes else (
                "Verified setup loaded" if setup.verified_code_hash else "Recorded setup loaded" if setup.source_run else "Setup loaded")
            self.setup_status.setStringValue_(detail)
            self.setup_status.setToolTip_(detail + "\n" + (setup.context_hash or setup.title))
            self.window.setTitle_("Over The Shoulder Coder · " + setup.title)
        else:
            self.setup_status.setStringValue_("Choose a setup for a new live task.")
            self.window.setTitle_("Over The Shoulder Coder" + (" · Synthetic demo" if self.demo else ""))
        if self.setup_catalog_errors:
            self.setup_status.setToolTip_("Some local setups could not be loaded: " + "; ".join(self.setup_catalog_errors))
        if getattr(self, "inspection_menu_item", None):
            self.inspection_menu_item.setState_(int(self.effective_settings().inspection_enabled))

    @objc.python_method
    def start_task_setup(self, setup, *, new_task=True):
        if new_task:
            self.newTask_(None)
            self.context.set_repo("")
            self.settings.project_folder = ""
        reset_provider_contexts()
        reset_provider_failures()
        self.task_setup = setup.for_live()
        self.context.set_goal(setup.goal)
        self.goal.setStringValue_(self.context.goal)
        self.remember_task_setup()
        self.refresh_setup_controls()
        self.checkpoint_if_enabled(force=True)
        self.status.setStringValue_(setup.title + " ready. Press Start following when ready.")

    @objc.python_method
    def remember_task_setup(self):
        self.settings.active_task_setup = self.task_setup.model_dump(mode="json") if self.task_setup else None
        self.settings.goal = self.context.goal
        if not self.demo:
            save_settings(self.settings)

    def loadTaskSetup_(self, sender):
        index = self.setup_selector.indexOfSelectedItem()
        if 0 <= index < len(self.task_setups):
            self.start_task_setup(self.task_setups[index])
            self.relayout()

    @objc.python_method
    def make_window(self):
        x, y, w, h = self.settings.window_bounds
        style = (
            A.NSWindowStyleMaskTitled
            | A.NSWindowStyleMaskClosable
            | A.NSWindowStyleMaskMiniaturizable
            | A.NSWindowStyleMaskResizable
        )
        self.window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, w, h), style, A.NSBackingStoreBuffered, False
        )
        self.window.setTitle_("Over The Shoulder Coder" + (" · Synthetic demo" if self.demo else ""))
        # Start with the prototype's exclusion from PyAutoGUI/Pillow capture.
        self.window.setSharingType_(A.NSWindowSharingNone)
        self.window.setReleasedWhenClosed_(False)
        self.window.setMinSize_((760, 520))
        self.window.setDelegate_(self)
        self.window.setBackgroundColor_(color("f8f4ec"))
        self.window.setLevel_(A.NSFloatingWindowLevel)
        self.root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        self.window.setContentView_(self.root)
        self.controls = {}
        for name, title, action in [
            ("help", "Help now", "helpNow:"),
            ("capture", "Capture now", "captureNow:"),
            ("capture_window", "Capture window", "captureWindow:"),
            ("say_window", "Say window", "toggleSayWindow:"),
            ("start", "Start following", "toggleRunning:"),
            ("settings", "Settings", "settings:"),
            ("project", "Project…", "selectProject:"),
            ("new", "New task", "newTask:"),
            ("sharing", "Sharing: Off", "toggleSharing:"),
            ("task", "Task…", "toggleComposer:"),
            ("practice", "Practice…", "practice:"),
            ("debug", "Debug", "toggleDebug:"),
        ]:
            self.controls[name] = button(self.root, title, self, action, checkbox=name in {"debug", "say_window"})
        self.controls["say_window"].setToolTip_(
            "Show a separate Say window with the same held/live selection. Window sharing stays off."
        )
        self.controls["sharing"].setToolTip_(
            "Off: visible to you, excluded from this app's screenshots. On: allow sharing; hide briefly for this app's captures. Starts Off each launch."
        )
        self.controls["capture_window"].setToolTip_(
            "Drag and resize a transparent capture frame on any display. Close it to keep the selected area."
        )
        self.goal = field(
            self.root,
            self.context.goal,
            "What are you working on? You can also let the screen and conversation establish this.",
        )
        self.goal.setTarget_(self)
        self.goal.setAction_("helpNow:")
        self.setup_selector = popup(self.root, [s.title for s in self.task_setups])
        self.setup_load = button(self.root, "Load new task", self, "loadTaskSetup:")
        self.setup_load.setToolTip_("Load this setup as a new task, paused. The previous task stays saved when session storage is enabled.")
        self.setup_status = label(self.root, "Choose a setup for a new live task.", size=12)
        self.source = popup(self.root, ["You", "Other person", "Uncertain speaker", "Screen / code"], "You")
        self.input_scroll, self.input = scroll_text(self.root, editable=True)
        self.add_button = button(self.root, "Add context", self, "addContext:")
        self.types_label = label(self.root, "Outputs", size=13, bold=True)
        self.types_scroll = A.NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 400))
        self.types_scroll.setHasVerticalScroller_(True)
        self.types_scroll.setAutohidesScrollers_(True)
        self.types_scroll.setDrawsBackground_(False)
        self.types_canvas = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 400))
        self.types_scroll.setDocumentView_(self.types_canvas)
        self.root.addSubview_(self.types_scroll)
        self.output_title = label(self.root, "Ready", size=17, bold=True)
        self.version_label = label(self.root, "", size=12)
        self.activity = label(self.root, "Paused", size=12)
        self.notice_label = label(self.root, "", size=12)
        self.notice_label.setTextColor_(color("a12d29"))
        self.annotation = button(self.root, "Comments", self, "changeView:", checkbox=True)
        self.annotation.setState_(1)
        self.pin = button(self.root, "Pin", self, "togglePin:")
        self.older = button(self.root, "Older", self, "olderOutput:")
        self.newer = button(self.root, "Newer", self, "newerOutput:")
        self.latest = button(self.root, "Latest", self, "latestOutput:")
        self.older.setToolTip_("Previous version of the selected output type.")
        self.newer.setToolTip_("Next version of the selected output type; keep it held.")
        self.latest.setToolTip_("Resume the latest output for this type and Say, including the separate Say window.")
        self.copy = button(self.root, "Copy clean", self, "copyClean:")
        self.copy_notes = button(self.root, "Copy with comments", self, "copyExplained:")
        self.export = button(self.root, "Export…", self, "exportArtifact:")
        self.body_scroll, self.body = scroll_text(self.root, monospace=True)
        self.code_scroll, self.code_text = code_scroll(self.root)
        self.body_scroll.on_user_scroll = self.hold_output_for_reading
        self.code_scroll.on_user_scroll = self.hold_output_for_reading
        self.code_scroll.setHidden_(True)
        self.code_info = label(self.root, "", size=12)
        self.code_info.setHidden_(True)
        self.graph_scroll = A.NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
        self.graph_scroll.setHasVerticalScroller_(True)
        self.graph_scroll.setAutohidesScrollers_(True)
        self.graph_scroll.setBorderType_(A.NSBezelBorder)
        self.graph = DiagramView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
        self.graph_scroll.setDocumentView_(self.graph)
        self.root.addSubview_(self.graph_scroll)
        self.graph_scroll.setHidden_(True)
        self.image_scroll = A.NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
        self.image_scroll.setHasVerticalScroller_(True)
        self.image_scroll.setAutohidesScrollers_(True)
        self.image_scroll.setBorderType_(A.NSBezelBorder)
        self.image_canvas = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
        self.image_view = A.NSImageView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
        self.image_view.setImageScaling_(A.NSImageScaleProportionallyUpOrDown)
        self.image_canvas.addSubview_(self.image_view)
        self.image_scroll.setDocumentView_(self.image_canvas)
        self.root.addSubview_(self.image_scroll)
        self.image_scroll.setHidden_(True)
        self.loaded_image_id = ""
        self.status = label(
            self.root, "Capture is paused. Cmd-Return asks for help; all capture starts explicitly.", size=12
        )
        self.root.layout_owner = self
        self.relayout()
        self.render_response()
        self.update_navigation_controls()
        if not self.demo:
            from otsc.recovery import load_placement

            placement = load_placement()
            if placement:
                try:
                    restore_placement(self.window, placement)
                except ValueError:
                    pass

    @objc.python_method
    def remember_window(self):
        writer = getattr(self, "recovery_writer", None)
        if not writer or self.closed or self.recovery_saving:
            return
        placement = capture_placement(self.window)
        if placement != self.recovery_placement:
            writer.submit(placement=placement)
            self.recovery_placement = placement

    def windowDidMove_(self, notification):
        self.remember_window()

    def windowDidResize_(self, notification):
        self.remember_window()

    @objc.python_method
    def capture_view_state(self):
        say_text, _, say_draft = self.say_presentation()
        draft = self.recovered_draft
        preview = self.current_work_preview()
        if preview:
            draft = {"category": GUIDANCE, "title": preview["data"]["title"], "text": preview["data"]["content"]}
        elif ("quick" in self.coordinator.active_lanes and not self.body_scroll.isHidden()
              and str(self.output_title.stringValue()).endswith(" · Draft")):
            draft = {"category": self.browser.active_key, "title": str(self.output_title.stringValue()), "text": str(self.body.string())}
        return ViewCheckpoint(
            window=capture_placement(self.window),
            say_window=capture_placement(self.say_window.window) if self.say_window else None,
            say_window_visible=self.settings.say_window_visible,
            say_scroll=tuple(self.say_window.scroll.contentView().bounds().origin) if self.say_window else (0, 0),
            say_draft_text=say_text if say_draft else "",
            scroll={name: tuple(getattr(self, name + "_scroll").contentView().bounds().origin)
                    for name in ("body", "code", "graph", "image")},
            comments=bool(self.annotation.state()),
            composer_open=self.composer_open, click_through=bool(self.window.ignoresMouseEvents()),
            goal_draft=redact(str(self.goal.stringValue())), context_draft=redact(str(self.input.string())),
            speaker_index=self.source.indexOfSelectedItem(),
            draft_category=draft["category"] if draft else "", draft_title=draft["title"] if draft else "",
            draft_text=draft["text"] if draft else "",
        )

    @objc.python_method
    def save_recovery_checkpoint(self, force=False):
        writer = getattr(self, "recovery_writer", None)
        if not writer or not writer.directory or self.recovery_saving:
            return
        now = time.monotonic()
        if not force and now - self.recovery_at < 2:
            return
        self.recovery_at, self.recovery_saving = now, True
        try:
            document = self.make_checkpoint()
            writer.submit(document=document)
        except (OSError, ValueError):
            self.trace.record("checkpoint_error", error_type="RecoveryError")
        finally:
            self.recovery_saving = False

    @objc.python_method
    def restore_view_scroll(self, view):
        if self.closed:
            return
        if not self.code_scroll.isHidden():
            self.code_text.finish_document_layout()
        for name, origin in view.scroll.items():
            if name not in {"body", "code", "graph", "image"}:
                continue
            scroll = getattr(self, name + "_scroll")
            clip = scroll.contentView()
            bounds = clip.bounds()
            position = clip.constrainBoundsRect_(NSMakeRect(*origin, bounds.size.width, bounds.size.height))
            clip.scrollToPoint_(position.origin)
            scroll.reflectScrolledClipView_(clip)
        if self.say_window:
            clip = self.say_window.scroll.contentView()
            bounds = clip.bounds()
            position = clip.constrainBoundsRect_(NSMakeRect(*view.say_scroll, bounds.size.width, bounds.size.height))
            clip.scrollToPoint_(position.origin)
            self.say_window.scroll.reflectScrolledClipView_(clip)

    @objc.python_method
    def make_menu(self):
        menu = A.NSMenu.alloc().init()
        app_item = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Over The Shoulder Coder", None, "")
        submenu = A.NSMenu.alloc().init()
        for title, action, key in [
            ("Help now", "helpNow:", "\r"),
            ("Settings…", "settings:", ","),
            ("Show / hide capture window", "captureWindow:", ""),
            ("Show / hide Say window", "toggleSayWindow:", ""),
            ("Capture primary display", "capturePrimaryDisplay:", ""),
            ("Toggle click-through", "toggleClickThrough:", "i"),
            ("Invert main window colors", "toggleInvertColors:", ""),
            ("Invert Say window colors", "toggleInvertSayColors:", ""),
            ("Toggle debug view", "toggleDebug:", "d"),
            ("Hide / show window", "toggleVisibility:", ""),
            ("New task", "newTask:", "n"),
            ("Task details…", "taskDetails:", ""),
            ("Practice session…", "practice:", ""),
            ("Save task session", "saveSession:", "s"),
            ("Save capture filter review…", "saveFilterReview:", ""),
            ("Open task session…", "openSession:", "o"),
            ("Resume last saved task", "resumeLastSession:", ""),
            ("Remember sessions locally", "toggleSessionMemory:", ""),
            ("Delete saved task sessions…", "deleteSessions:", ""),
            ("Inspect context before deep responses", "toggleInspection:", ""),
            ("Mark suggestion useful", "markUseful:", ""),
            ("Mark suggestion needs work", "markNeedsWork:", ""),
            ("Show diagnostics", "showDiagnostics:", ""),
            ("Load synthetic code example", "demoCode:", ""),
            ("Load synthetic design example", "demoDesign:", ""),
            ("Quit Over The Shoulder Coder", "quit:", "q"),
        ]:
            item = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            item.setTarget_(self)
            if action == "toggleSessionMemory:":
                item.setState_(int(self.settings.local_session_memory))
                self.memory_menu_item = item
            if action == "toggleInspection:":
                item.setState_(int(self.effective_settings().inspection_enabled))
                self.inspection_menu_item = item
            if action == "toggleSayWindow:":
                item.setState_(int(self.settings.say_window_visible))
                self.say_window_menu_item = item
            if action in {"toggleClickThrough:", "toggleDebug:"}:
                item.setKeyEquivalentModifierMask_(A.NSEventModifierFlagCommand | A.NSEventModifierFlagShift)
            submenu.addItem_(item)
        app_item.setSubmenu_(submenu)
        menu.addItem_(app_item)
        edit = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
        edit_menu = A.NSMenu.alloc().initWithTitle_("Edit")
        for title, action, key in [
            ("Undo", "undo:", "z"),
            ("Cut", "cut:", "x"),
            ("Copy", "copy:", "c"),
            ("Paste", "paste:", "v"),
            ("Select All", "selectAll:", "a"),
        ]:
            edit_menu.addItemWithTitle_action_keyEquivalent_(title, action, key)
        edit.setSubmenu_(edit_menu)
        menu.addItem_(edit)
        A.NSApp.setMainMenu_(menu)

    @objc.python_method
    def relayout(self):
        if not hasattr(self, "status"):
            return
        w, h = self.root.bounds().size
        overlay = bool(self.window.ignoresMouseEvents())
        x, toolbar_y = 12, 12
        for name, width in [("help", 88), ("start", 130), ("capture", 100), ("capture_window", 136), ("say_window", 112),
                            ("task", 72), ("practice", 98), ("new", 86), ("settings", 82), ("debug", 76)]:
            self.controls[name].setHidden_(overlay)
            if x + width > w - 12:
                x, toolbar_y = 12, toolbar_y + 36
            frame(self.controls[name], x, toolbar_y, width, 30)
            x += width + 4
        expanded = (self.composer_open or self.debug_mode) and not overlay
        for control in (self.goal, self.source, self.add_button, self.input_scroll, self.controls["project"], self.controls["sharing"],
                        self.setup_selector, self.setup_load, self.setup_status):
            control.setHidden_(not expanded)
        top = 12 if overlay else toolbar_y + 46
        if expanded:
            frame(self.setup_selector, 14, top, min(330, w - 420), 28)
            frame(self.setup_load, min(350, w - 390), top, 130, 28)
            frame(self.setup_status, min(490, w - 250), top + 3, max(220, w - 510), 28)
            top += 36
            frame(self.goal, 16, top, w - 250, 28)
            frame(self.controls["project"], w - 226, top, 100, 28)
            frame(self.controls["sharing"], w - 124, top, 110, 28)
            frame(self.source, 14, top + 36, 176, 28)
            frame(self.add_button, 14, top + 69, 176, 28)
            frame(self.input_scroll, 198, top + 36, w - 214, 62)
            top += 112
        sidebar = min(236, max(194, w * .22))
        main_x, main_w = sidebar + 24, w - sidebar - 40
        bottom = (h - 12) if overlay else h - (148 if self.debug_mode else 106)
        self.types_label.setHidden_(overlay)
        frame(self.types_label, 18, top, sidebar - 12, 24)
        frame(self.types_scroll, 12, top if overlay else top + 30, sidebar, (h - top - 12) if overlay else (h - top - 70))
        frame(self.output_title, main_x, top, main_w if overlay else main_w - 174, 27)
        frame(self.annotation, w - 188, top, 176, 28)
        notice_height = 42 if self.notice_text else 0
        self.notice_label.setHidden_(not self.notice_text)
        self.notice_label.setStringValue_(self.notice_text)
        frame(self.notice_label, main_x, top + 32, main_w, 40)
        for scroll in (self.body_scroll, self.graph_scroll, self.image_scroll):
            frame(scroll, main_x, top + 38 + notice_height, main_w, bottom - top - 38 - notice_height)
        code_top = top + 38 + notice_height
        frame(self.code_info, main_x, code_top, main_w, 28)
        frame(self.code_scroll, main_x, code_top + 30, main_w, bottom - code_top - 30)
        picture = self.image_view.image()
        if picture:
            width = self.image_scroll.contentSize().width
            height = width * picture.size().height / max(1, picture.size().width)
            self.image_canvas.setFrameSize_((width, max(height, self.image_scroll.contentSize().height)))
            frame(self.image_view, 0, 0, width, height)
        if getattr(self.graph, "artifact", None):
            width = self.graph_scroll.contentSize().width
            _, height = diagram_layout(self.graph.artifact, width)
            self.graph.setFrameSize_((width, height + 240))
            self.graph.setNeedsDisplay_(True)
        for control in (self.pin, self.copy, self.export, self.older, self.newer, self.latest, self.version_label, self.activity):
            control.setHidden_(overlay)
        if overlay:
            self.annotation.setHidden_(True)
            self.copy_notes.setHidden_(True)
        for control, offset, width in [(self.pin, 0, 72), (self.copy, 76, 100), (self.copy_notes, 180, 155), (self.export, 339, 88)]:
            frame(control, main_x + offset, bottom + 10, width, 30)
        frame(self.version_label, main_x, bottom + 52, max(90, main_w - 260), 25)
        frame(self.older, w - 258, bottom + 48, 76, 30)
        frame(self.newer, w - 178, bottom + 48, 76, 30)
        frame(self.latest, w - 98, bottom + 48, 82, 30)
        frame(self.activity, 18, h - 36, sidebar - 10, 24)
        self.status.setHidden_(overlay or not self.debug_mode)
        frame(self.status, main_x, h - 57, main_w, 46)
        rows = self.browser.rows(self.debug_mode)
        width = self.types_scroll.contentSize().width
        self.types_canvas.setFrameSize_((width, max(self.types_scroll.contentSize().height, len(rows) * 44)))
        for index, row in enumerate(rows):
            if row[0] in self.type_buttons:
                frame(self.type_buttons[row[0]], 0, index * 44, width, 42)

    @objc.python_method
    def apply_settings(self, settings):
        self.pause()
        reset_provider_contexts()
        reset_provider_failures()
        if getattr(self, "context_preparer", None):
            self.context_preparer.cancel(reset=True)
        if self.capture_selector:
            self.capture_selector.dispose()
            self.capture_selector = None
        recovery_changed = settings.recover_stalls != self.settings.recover_stalls
        if getattr(self, "task_setup", None):
            self.task_setup = self.task_setup.with_settings(settings)
            settings = settings.model_copy(update={
                key: getattr(self.settings, key) for key in (*MODEL_ROLES, *GENERATION_FLAGS)
            }, deep=True)
        self.settings = settings
        self.configure_session_storage()
        if recovery_changed and self.recovery_writer:
            from otsc.recovery import RecoveryWriter, send_heartbeat

            self.recovery_writer.close()
            self.recovery_writer = RecoveryWriter(getattr(self.options, "recovery_directory", None) if settings.recover_stalls else None)
            send_heartbeat(getattr(self.options, "recovery_fd", None), b"E" if settings.recover_stalls else b"D")
        if settings.capture_filter_enabled and not self.demo:
            self.filter_restore_backlog.extend(quarantine_legacy_context(self.context))
        elif not settings.capture_filter_enabled:
            self.context.capture_filter_version = ""
            while self.filter_restore_backlog:
                self.apply_context_event(self.filter_restore_backlog.popleft())
        self.controls["capture_window"].setTitle_("Capture window")
        self.notice_text = ""
        self.trace.enabled = settings.operational_metadata and not self.demo
        self.configure_ui_watchdog()
        self.coordinator.hourly_limit = settings.hourly_requests
        self.coordinator.cancel()
        self.image_worker.cancel()
        self.remember_task_setup()
        self.refresh_setup_controls()
        self.checkpoint_if_enabled(force=True)
        self.status.setStringValue_("Settings saved. Press Start following or Help now when ready.")

    def settings_(self, sender):
        if self.demo:
            self.status.setStringValue_(
                "Synthetic demo uses no providers. Launch without --demo to configure live models."
            )
            return
        self.pause()
        if self.capture_selector and self.capture_selector.window.isVisible():
            self.capture_selector.hide()
        self.preferences = Preferences.alloc().initWithController_(self)
        self.preferences.window.makeKeyAndOrderFront_(None)

    def helpNow_(self, sender):
        if getattr(self, "interviewer_token", None) or (getattr(self, "practice_pending", None) and self.manual_help_pending):
            return
        reset_provider_failures()
        if getattr(self, "context_preparer", None):
            self.context_preparer.cancel()
        self.context.set_goal(str(self.goal.stringValue()))
        self.refresh_setup_controls()
        self.flush_context()
        if not self.demo and not self.settings.configured:
            Controller.cancel_practice_prompt(self)
            Controller.refresh_practice(self, "Configure the models, then press Next again.")
            self.settings_(None)
            return
        if self.demo:
            if getattr(self, "practice_pending", None):
                self.preserve_interrupted_output()
                self.coordinator.cancel()
            if not getattr(self, "practice_pending", None) or self.commit_practice_prompt():
                self.coordinator.request(manual=True)
            return
        self.preserve_interrupted_output()
        self.coordinator.cancel()
        self.manual_help_pending = True
        self.pending_manual = True
        self.awaiting_audio_flush = None
        self.manual_audio_filters = self.capture_filter.pending_ids("audio_filter") if self.capture_filter else frozenset()
        if self.audio and not self.audio.stop_event.is_set() and self.settings.transcription != "disabled":
            self.awaiting_audio_flush = self.audio.flush_for_help(stop_capture=self.stop_voice_after_help)
        if not getattr(self, "practice_pending", None) or self.practice_pending[0].kind != "closing":
            self.capture_context(request_after=False)
            self.context_build_pending = True
            self.capture_request_after = True
        self.send_manual_help_if_ready()

    @objc.python_method
    def send_manual_help_if_ready(self):
        worker = getattr(self, "capture_filter", None)
        audio_waiting = bool(worker and worker.pending_ids("audio_filter") & self.manual_audio_filters)
        if (self.manual_help_pending and self.awaiting_audio_flush is None
                and not audio_waiting
                and not getattr(self, "filter_restore_backlog", ())
                and not (getattr(self, "capture_filter", None) and self.capture_filter.restoring())
                and (getattr(self, "practice_pending", None) or self.context.snapshot().observations or not (self.capture_busy or (
                    getattr(self, "capture_filter", None) and self.capture_filter.pending("screen_filter"))))):
            self.manual_help_pending = False
            self.pending_manual = False
            self.flush_context()
            should_request = not getattr(self, "practice_pending", None) or self.commit_practice_prompt()
            if should_request:
                self.auto_speech_speaker = ""
                self.auto_speech_burst_start = 0.0
                self.auto_speech_term = ""
                self.auto_speech_burst_text = ""
                self.last_other_speech_at = 0.0
                self.calm_auto_eligible_since = 0.0
                self.calm_auto_triggered_rev = self.context.evidence_revision
                self.coordinator.request(manual=True)
            self.finish_voice_capture()

    @objc.python_method
    def finish_voice_capture(self):
        if self.stop_voice_after_help:
            self.stop_voice_after_help = False
            if self.audio and not self.running:
                self.audio.stop()
                self.audio = None

    def addContext_(self, sender):
        text = str(self.input.string()).strip()
        if not text:
            return
        self.context.set_goal(str(self.goal.stringValue()))
        self.refresh_setup_controls()
        choice = str(self.source.titleOfSelectedItem())
        channel, speaker, kind = {
            "You": ("typed", "primary_user", "note"),
            "Other person": ("typed", "other_people", "note"),
            "Uncertain speaker": ("typed", "uncertain", "note"),
            "Screen / code": ("screen", "not_applicable", "screen"),
        }[choice]
        if kind == "screen" and self.capture_filter and self.settings.capture_filter_enabled:
            self.queue_capture_filter({"type": "capture_done", "screen": (text, ""), "at": time.time(), "_interrupting": True})
        else:
            self.context.add(kind, text, channel, speaker, interrupting=True)
        self.input.setString_("")
        self.status.setStringValue_("Context added. Press Help now, or let following pick it up.")
        self.refresh_body()

    def captureNow_(self, sender):
        if self.demo:
            self.status.setStringValue_(
                "Capture is disabled in the synthetic demo. Add typed context to exercise the workflow."
            )
            return
        self.capture_context(request_after=False)

    def captureWindow_(self, sender):
        if self.capture_selector and self.capture_selector.window.isVisible():
            self.capture_selector.hide()
            return
        if self.capture_selector is None:
            self.capture_selector = CaptureFrame.alloc().initWithController_(self)
        self.capture_selector.show(self.settings.screen_region)

    @objc.python_method
    def set_capture_region(self, region, *, persist):
        self.settings.screen_region = region
        visible = bool(self.capture_selector and self.capture_selector.window.isVisible())
        self.controls["capture_window"].setTitle_("Hide frame" if visible else "Capture window")
        x, y, width, height = region
        self.controls["capture_window"].setToolTip_(
            f"Capturing {width} × {height} at {x}, {y}. Drag the frame to another display; resize any edge. "
            "Closing the frame keeps this area. Use Capture primary display in the app menu to reset."
        )
        if persist and not self.demo:
            save_settings(self.settings)

    def capturePrimaryDisplay_(self, sender):
        if self.capture_selector:
            self.capture_selector.dispose()
            self.capture_selector = None
        self.settings.screen_region = None
        self.controls["capture_window"].setTitle_("Capture window")
        self.controls["capture_window"].setToolTip_("Capturing the primary display. Open a frame to select a smaller area.")
        if not self.demo:
            save_settings(self.settings)

    def toggleRunning_(self, sender):
        if self.running:
            self.pause()
            return
        if self.demo:
            self.running = True
            self.next_capture = time.monotonic() + self.settings.interval_seconds
            self.controls["start"].setTitle_("Pause following")
            self.status.setStringValue_(
                "Synthetic cadence is active. Unchanged context will not regenerate a response."
            )
            Controller.refresh_practice(self)
            return
        if not self.settings.configured:
            self.settings_(None)
            return
        self.context.set_goal(str(self.goal.stringValue()))
        self.refresh_setup_controls()
        if not getattr(self, "context_preparer", None):
            self.context_preparer = ContextPreparer(lambda lane: self.get_provider(lane, preparing=True), self.trace)
        self.context_preparer.start(self.context.snapshot())
        try:
            if self.audio is None or self.audio.stop_event.is_set():
                self.audio = AudioCapture(self.settings, self.events, self.credentials)
                self.audio.start()
            self.voice_started_audio = False
            self.running = True
            self.controls["start"].setTitle_("Pause following")
            self.next_capture = 0
            self.capture_context(request_after=True)
            Controller.refresh_practice(self)
        except Exception as error:
            self.pause()
            self.status.setStringValue_(redact(str(error)))

    @objc.python_method
    def pause(self):
        Controller.cancel_practice_prompt(self)
        self.running = False
        self.preserve_interrupted_output()
        if getattr(self, "context_preparer", None):
            self.context_preparer.cancel()
        self.screen.invalidate_frame()
        self.capture_generation += 1
        if self.capture_token:
            self.capture_token.cancel()
        self.finish_screen_capture(self.capture_id)
        self.context_builder.cancel()
        if getattr(self, "capture_filter", None):
            unfinished = self.capture_filter.cancel()
            for item in reversed(unfinished):
                if "_restored_source_id" in item:
                    self.filter_restore_backlog.appendleft(item)
        self.context_build_pending = self.auto_help_pending = False
        self.auto_speech_speaker = ""
        self.auto_speech_burst_start = 0.0
        self.auto_speech_term = ""
        self.auto_speech_burst_text = ""
        self.last_other_speech_at = 0.0
        self.calm_auto_eligible_since = 0.0
        self.capture_request_after = False
        self.pending_manual = False
        self.manual_help_pending = False
        self.awaiting_audio_flush = None
        self.manual_audio_filters = frozenset()
        self.voice_recording = False
        self.voice_started_audio = False
        self.stop_voice_after_help = False
        self.flush_context()
        if self.audio:
            self.audio.stop()
            self.audio = None
        self.coordinator.cancel()
        self.render_response()
        self.controls["start"].setTitle_("Start following")
        self.status.setStringValue_("Following paused. Current work stays available.")
        Controller.refresh_practice(self)

    @objc.python_method
    def capture_context(self, request_after=False):
        if self.capture_busy:
            self.capture_request_after |= request_after
            return
        self.context.set_goal(str(self.goal.stringValue()))
        self.capture_busy = True
        self.capture_request_after = request_after
        generation = self.capture_generation
        identity = self.capture_id = uuid4().hex
        token = self.capture_token = Cancellation()
        settings = Controller.runtime_settings(self).model_copy(deep=True)
        root = self.context.repo_root
        goal = self.context.goal
        hide_for_capture = bool(settings.capture_screen and self.window_sharing and not self.overlay_hidden
                                and self.window.isVisible() and not self.window.isMiniaturized())
        if settings.capture_screen:
            self.capture_frame_pending = True
            self.controls["sharing"].setEnabled_(False)
        if hide_for_capture:
            self.capture_hidden_for = identity
            self.window.orderOut_(None)
        if settings.capture_screen:
            from otsc.settings import CODEX_TIER_LABELS
            processing = " / ".join(value for value in (settings.ocr.reasoning, CODEX_TIER_LABELS[settings.ocr.service_tier]) if value)
            model = settings.ocr.model + (f" ({processing})" if processing else "")
            self.status.setStringValue_(f"Reading the screen with {model}…")
        else:
            self.status.setStringValue_("Reading the selected project…")

        finish_scheduled = threading.Event()

        def finish_capture():
            if not finish_scheduled.is_set():
                finish_scheduled.set()
                # Dispatch directly to AppKit; do not wait for the 100 ms event poll.
                AppHelper.callAfter(self.finish_screen_capture, identity)

        def worker():
            result = {"type": "capture_done", "generation": generation, "capture_id": identity, "root": root,
                      "at": time.time(), "_continuous_capture": bool(request_after)}
            started = time.monotonic()
            stage = "screen_capture"
            try:
                try:
                    token.check()
                    if settings.capture_screen:
                        if hide_for_capture:
                            token.event.wait(0.010)
                            token.check()
                        try:
                            _, path = self.screen.capture(
                                settings.screen_region,
                                keep_image=True, full_resolution=True, on_captured=finish_capture,
                                on_region_changed=lambda region: self.events.put({
                                    "type": "capture_region_recovered", "generation": generation,
                                    "previous_region": settings.screen_region}),
                                skip_unchanged=request_after,
                            )
                        except UnchangedScreen as unchanged:
                            path = None
                            result["unchanged_screen"] = True
                            result["unchanged_frame_path"] = unchanged.path
                finally:
                    # Also restore on screenshot failure or cancellation before capture.
                    finish_capture()
                if settings.capture_screen and path:
                    stage = "screen_ocr"
                    token.check()
                    progress = Progress(lambda text: None, self.trace, request_id=identity, lane="ocr")
                    reading = read_screen(path, provider_for(settings.ocr, self.credentials), token, progress, at=result["at"])
                    result["screen"] = (reading.visible_text, path)
                    result["reading"] = reading.model_dump()
                if root:
                    stage = "project_read"
                    token.check()
                    result["files"], result["files_message"] = read_project(root, focus=goal)
                token.check()
            except Cancelled:
                result["cancelled"] = True
            except Exception as error:
                result["error"] = redact(str(error))[:450]
                result["error_type"] = type(error).__name__
            result["seconds"] = time.monotonic() - started
            self.trace.record("screen_reading_finished", request_id=identity, lane="ocr",
                              outcome="cancelled" if result.get("cancelled") else "error" if result.get("error") else "success",
                              step=stage, error_type=result.get("error_type"),
                              elapsed_ms=round(result["seconds"] * 1000))
            self.events.put(result)

        threading.Thread(target=worker, name="otsc-screen-reader", daemon=True).start()

    @objc.python_method
    def finish_screen_capture(self, identity):
        if identity != self.capture_id:
            return
        self.capture_frame_pending = False
        self.controls["sharing"].setEnabled_(True)
        if identity and self.capture_hidden_for == identity:
            self.capture_hidden_for = ""
            if not self.closed and not self.overlay_hidden:
                self.window.orderFrontRegardless()

    def toggleSharing_(self, sender):
        if self.capture_frame_pending:
            return
        self.window_sharing = not self.window_sharing
        self.window.setSharingType_(A.NSWindowSharingReadOnly if self.window_sharing else A.NSWindowSharingNone)
        self.controls["sharing"].setTitle_("Sharing: On" if self.window_sharing else "Sharing: Off")
        self.status.setStringValue_(
            "Sharing on: window can be shared; hidden briefly for this app's own screenshots."
            if self.window_sharing else "Sharing off: window excluded from this app's screenshots, but still visible to you."
        )

    def selectProject_(self, sender):
        if self.demo:
            self.status.setStringValue_("The synthetic demo does not read local project files.")
            return
        panel = A.NSOpenPanel.openPanel()
        panel.setCanChooseDirectories_(True)
        panel.setCanChooseFiles_(False)
        panel.setAllowsMultipleSelection_(False)
        panel.setMessage_(
            "Select the project whose source files may be included in assistance requests. The app only reads this folder."
        )
        if panel.runModal() == A.NSModalResponseOK:
            root = str(panel.URL().path())
            self.context.set_repo(root)
            self.settings.project_folder = root
            save_settings(self.settings)
            self.status.setStringValue_("Reading selected project…")
            generation = self.capture_generation

            def read():
                try:
                    files, message = read_project(root, focus=self.context.goal)
                    self.events.put(
                        {"type": "project", "root": root, "files": files, "message": message, "generation": generation}
                    )
                except Exception as error:
                    self.events.put({"type": "notice", "message": redact(str(error))})

            threading.Thread(target=read, daemon=True).start()

    def tick_(self, timer):
        if self.closed:
            return
        for source in (self.events, self.context_builder.events, self.coordinator.events):
            for _ in range(100):
                try:
                    event = source.get_nowait()
                except queue.Empty:
                    break
                self.handle_event(event)
        now = time.monotonic()
        if getattr(self, "filter_restore_backlog", None) and self.capture_filter:
            while self.filter_restore_backlog and self.capture_filter.pending() < 16:
                restored_event = self.filter_restore_backlog[0]
                if not self.capture_filter.submit(restored_event, self.capture_generation, self.context.session_id, self.context.goal):
                    break
                self.filter_restore_backlog.popleft()
        if self.running and now >= self.next_capture:
            if self.demo:
                self.next_capture = now + self.settings.interval_seconds
                if Controller.practice_answers_ready(self):
                    self.coordinator.request()
            elif not self.capture_busy:
                self.capture_context(request_after=True)
        if not self.demo:
            restoring = bool(getattr(self, "filter_restore_backlog", ())) or bool(getattr(self, "capture_filter", None) and self.capture_filter.restoring())
            if not restoring and (self.running or self.context_build_pending):
                if self.context_builder.request():
                    self.context_build_pending = False
            if (not restoring and (self.running or self.auto_help_pending) and not self.manual_help_pending
                    and not self.voice_recording and Controller.practice_answers_ready(self)):
                if now >= self.next_answer_attempt:
                    if Controller.calm_auto_should_wait(self, now):
                        self.next_answer_attempt = now + 0.1
                    elif Controller.calm_auto_has_eligible_change(self):
                        requested = self.coordinator.request()
                        if requested:
                            self.auto_speech_speaker = ""
                            self.auto_speech_burst_start = 0.0
                            self.auto_speech_term = ""
                            self.auto_speech_burst_text = ""
                            self.last_other_speech_at = 0.0
                            self.calm_auto_eligible_since = 0.0
                            self.calm_auto_triggered_rev = self.context.evidence_revision
                        self.next_answer_attempt = now + (0.1 if requested else 1)
                        if requested or self.context.revision == self.coordinator.last_requested_revision:
                            self.auto_help_pending = False
                    else:
                        self.auto_help_pending = False
                        self.next_answer_attempt = now + 0.25
        if self.options.smoke_test:
            self.smoke_tick()
        elif not self.demo:
            self.checkpoint_if_enabled()
        self.update_activity()
        if getattr(self, "practice_log", None):
            self.record_practice_visible()

    @objc.python_method
    def handle_event(self, event):
        kind = event["type"]
        if getattr(self, "practice_log", None) and event.get("job") and kind == "progress":
            self.practice_log.model_event(event, current=self.coordinator.event_is_current(event))
        elif getattr(self, "practice_log", None) and kind == "started":
            for job in self.coordinator.lane_jobs.values():
                if job.request_id == event["request_id"]:
                    self.practice_log.model_event({"type": "started", "job": job}, current=True)
        if kind == "midi":
            self.midi_action(event["action"])
        elif kind == "practice_interviewer_ready":
            self.finish_interviewer_turn(event)
        elif kind == "practice_review_ready":
            if self.practice and self.practice.run_id == event["run_id"]:
                self.refresh_practice("Review could not be saved: " + event["error"] if event.get("error") else "Practice review saved locally.")
                if event.get("open") and event.get("path"):
                    A.NSWorkspace.sharedWorkspace().openURL_(A.NSURL.fileURLWithPath_(event["path"]))
        elif kind == "midi_status":
            self.status.setStringValue_(event["message"])
        elif kind == "capture_region_recovered":
            if (event["generation"] == self.capture_generation
                    and self.settings.screen_region == event["previous_region"]):
                self.capturePrimaryDisplay_(None)
                self.status.setStringValue_("The saved capture area failed. Switched to the primary display; use Capture window to select another area.")
                self.trace.record("capture_region_recovered", reason="primary_retry_succeeded")
        elif kind == "capture_done":
            if event.get("capture_id") != self.capture_id:
                return
            self.capture_busy = False
            self.capture_token = None
            if event["generation"] != self.capture_generation or event.get("cancelled"):
                return
            if event.get("reading") and event.get("screen"):
                self.screen.accept_frame(event["screen"][1])
            if event.get("unchanged_screen"):
                if not self.context.refresh_screen(event.get("unchanged_frame_path", ""), event["at"]):
                    if not (getattr(self, "capture_filter", None) and self.capture_filter.pending("screen_filter")):
                        self.screen.invalidate_frame()  # Missing prior evidence needs a fresh OCR read.
            if event.get("screen") and getattr(self, "capture_filter", None) and self.settings.capture_filter_enabled:
                self.queue_capture_filter({**event, "_request_after_filter": self.capture_request_after or self.manual_help_pending})
                if "files" in event:
                    self.context.set_verified_files(event["root"], event["files"])
            else:
                self.apply_context_event(event)
            if event.get("error"):
                self.notice_text = event["error"][:350]
                self.relayout()
                self.capture_failures += 1
                self.next_capture = time.monotonic() + min(60, 2 ** min(self.capture_failures, 6))
            else:
                self.capture_failures = 0
                # Only error retries and screen-disabled project polling wait.
                # Successful visual reading starts the next fresh frame immediately.
                self.next_capture = (time.monotonic() + self.settings.unchanged_screen_poll_seconds
                                     if event.get("unchanged_screen") else 0) if self.settings.capture_screen \
                    else time.monotonic() + self.settings.interval_seconds
                self.context_build_pending = True
            self.status.setStringValue_(
                event.get("error") or event.get("files_message") or (
                    "Screen read; checking captured context…" if getattr(self, "capture_filter", None) and self.capture_filter.pending("screen_filter")
                    else "Current screen added to context.")
            )
            should_request = self.capture_request_after
            self.capture_request_after = False
            if self.manual_help_pending:
                self.send_manual_help_if_ready()
            if should_request:
                self.auto_help_pending = True
            self.refresh_passive_views()
        elif kind == "capture_filtered":
            job = event["job"]
            if not self.capture_filter.accept(event):
                return
            if job.generation != self.capture_generation or job.session_id != self.context.session_id:
                return
            if event.get("error"):
                self.notice_text = "Captured context withheld: " + event["error"]
                self.status.setStringValue_(self.notice_text)
                # Keep unprocessed capture out of context, but continue Help now
                # from the observations already available.
                if job.event["type"] != "speech":
                    self.screen.invalidate_frame()
                    self.next_capture = time.monotonic() + 2
                self.relayout()
            elif event.get("filtered"):
                self.apply_context_event(event["filtered"])
                self.context_build_pending = True
                self.auto_help_pending |= self.running or bool(event["filtered"].get("_request_after_filter"))
                if self.notice_text.startswith(("Captured context withheld:", "Capture filter is busy.")):
                    self.notice_text = ""
                    self.relayout()
                self.status.setStringValue_(f"Captured context checked · {event['seconds']:.2f}s.")
                self.refresh_passive_views()
            self.send_manual_help_if_ready()
        elif kind == "project":
            if event["generation"] == self.capture_generation:
                self.context.set_verified_files(event["root"], event["files"])
                self.context_build_pending = self.running
                self.status.setStringValue_(event["message"])
                self.refresh_passive_views()
        elif kind in {"speech", "audio_status", "audio_error", "audio_flushed"}:
            if not self.audio or self.audio.id != event["capture_id"]:
                return
            if kind == "audio_flushed":
                if event["flush_id"] == self.awaiting_audio_flush:
                    self.awaiting_audio_flush = None
                    # Freeze the boundary here: subsequent speech is for the next
                    # answer, even if its filter finishes before these jobs do.
                    self.manual_audio_filters = self.capture_filter.pending_ids("audio_filter") if self.capture_filter else frozenset()
                    if not event["complete"]:
                        self.manual_audio_filters = frozenset()
                        self.status.setStringValue_(
                            "Recent speech could not be finished. Using the context already available."
                        )
                        self.notice_text = "Recent speech could not be finished. Check the audio settings."
                        self.relayout()
                    self.send_manual_help_if_ready()
            elif kind == "speech":
                if getattr(self, "capture_filter", None) and self.settings.capture_filter_enabled:
                    self.queue_capture_filter(event)
                else:
                    self.apply_context_event(event)
                    self.status.setStringValue_(f"Heard {event['speaker']} through {event['channel']}. Context updated.")
                    self.refresh_passive_views()
            else:
                if kind == "audio_error":
                    self.notice_text = event["message"][:350]
                    self.relayout()
                    self.awaiting_audio_flush = None
                    self.manual_audio_filters = frozenset()
                    self.voice_recording = False
                    self.voice_started_audio = False
                    self.finish_voice_capture()
                    self.send_manual_help_if_ready()
                self.status.setStringValue_(event["message"])
        elif kind == "context_built":
            changed = self.context_builder.accept(event)
            if changed:
                self.refresh_passive_views()
            elif event.get("error") and not event["job"][2].event.is_set():
                self.status.setStringValue_("Context update failed; keeping existing context. " + event["error"])
        elif kind == "image_ready":
            self.accept_image(event)
        elif kind == "started":
            self.recovered_draft = None
            self.notice_text = ""
            if self.work_preview and self.work_preview["job"].token.event.is_set():
                self.work_preview["status"] = "cancelled"
                self.render_response()
            if self.say_preview and self.say_preview.get("job") and self.say_preview["job"].token.event.is_set():
                self.say_preview["status"] = "cancelled"
                self.refresh_say_window()
            self.update_activity()
            self.relayout()
            self.status.setStringValue_(
                "Checking whether new evidence warrants another answer…" if event.get("reviewing")
                else f"Say, Code & Answers, and Visuals started · context {event['revision']}."
            )
        elif (kind == "progress" and self.coordinator.event_is_current(event)
              and event["lane"] in self.coordinator.active_lanes):
            if event["lane"] == "quick" and event["message"].startswith("Reply draft: "):
                self.hold_say_selection()
                self.say_preview = {
                    "job": event["job"], "text": event["message"][13:],
                    "identity": event["job"].request_id + ":quick",
                    "session_id": event["job"].snapshot.session_id,
                    "task_revision": event["job"].snapshot.task_revision,
                }
                self.refresh_say_window()
                self.record_practice_presentation("quick", event["job"])
            if event["lane"] == "deep" and event["message"].startswith("Work draft: "):
                self.hold_selected_work_preview()
                try:
                    data = json.loads(event["message"][12:])
                    if not isinstance(data, dict) or not isinstance(data.get("content"), str) or not data["content"]:
                        return
                    data["presentation"] = data.get("presentation") if data.get("presentation") in ("code", "text", "json") else "text"
                    data["title"] = data.get("title") if isinstance(data.get("title"), str) else "Answer"
                    data["key"] = data.get("key") if isinstance(data.get("key"), str) else "answer"
                    data["complete"] = data.get("complete") is True
                except ValueError:
                    return
                self.work_preview = {"job": event["job"], "data": data, "status": "streaming"}
                if data["presentation"] == "code" and data["complete"]:
                    ann = data.get("annotation_count", 0)
                    tot = data.get("total_lines", 0)
                    note_msg = f"Code ready · line notes ({ann}/{tot})…" if ann and tot else "Code ready · writing line notes…"
                    self.status.setStringValue_("Code & Answers · " + note_msg)
                else:
                    self.status.setStringValue_("Code & Answers · " + ("Finishing the response…" if data["complete"] else "Streaming draft…"))
                if self.browser.active_key == GUIDANCE and (not self.browser.frozen or self.held_work_preview):
                    if not self.output_text().selectedRange().length:
                        self.refresh_body()
                        self.update_navigation_controls()
                self.record_practice_presentation("deep", event["job"])
                return
            self.status.setStringValue_(event["lane"].capitalize() + ": " + event["message"][:280])
            if (event["lane"] == "quick" and event["message"].startswith("Reply draft: ")
                    and self.browser.state.auto_pick and not self.browser.visible):
                self.browser.select_type(REPLIES, follow=True, automatic=True)
                self.update_type_list()
            if (
                event["lane"] == "quick"
                and event["message"].startswith(("Draft: ", "Reply draft: "))
                and not self.browser.frozen
                and self.browser.active_key in ({REPLIES} if event["message"].startswith("Reply draft: ") else {"", GUIDANCE})
                and not self.output_text().selectedRange().length
                and self.context.task_revision == self.coordinator.last_requested_task_revision
            ):
                reply = event["message"].startswith("Reply draft: ")
                self.output_title.setStringValue_("Suggested reply · Draft" if reply else "Quick guidance · Draft")
                retain_text(self.body, event["message"][13 if reply else 7:])
        elif kind in {"result", "error", "cancelled", "unchanged"}:
            accepted = self.coordinator.accept(event)
            if getattr(self, "practice_log", None):
                self.practice_log.model_event(event, current=accepted)
            if not accepted:
                return
            self.hold_say_selection()
            if self.say_preview and self.say_preview.get("job") is event["job"]:
                if kind in {"error", "cancelled"} and self.say_preview["text"]:
                    self.say_preview["status"] = kind
                else:
                    self.say_preview = None
            elif kind == "result" and event["job"].lane == "quick":
                # A new answer may complete without any streamed preview.
                # Replace an earlier interrupted live draft; held text stays held.
                self.say_preview = None
            if event["job"].lane == "quick" and kind != "result":
                if self.browser.active_key == REPLIES:
                    self.refresh_body()
                self.refresh_say_window()
            self.hold_selected_work_preview()
            work_finished = event["job"].lane == "deep"
            if kind == "result" and work_finished and self.work_preview and self.work_preview["job"] is not event["job"]:
                self.work_preview = None
            work_preview_changed = bool(work_finished and self.work_preview and self.work_preview["job"] is event["job"])
            if work_finished:
                if self.held_work_preview and self.held_work_preview["job"] is event["job"]:
                    self.held_work_preview["status"] = "finished" if kind == "result" else kind
                preview = self.work_preview
                if preview and preview["job"] is event["job"]:
                    notes = getattr(event.get("response"), "_delivery_notes", [])
                    missing_notes = any(note.get("reason") == "artifact_annotations_incomplete" for note in notes)
                    present = any(artifact.id == preview["data"]["key"]
                                  for artifact in getattr(event.get("response"), "artifacts", []))
                    if kind == "result" and missing_notes and not present and preview["data"]["complete"]:
                        preview["status"] = "notes_unavailable"
                        if self.held_work_preview and self.held_work_preview["job"] is event["job"]:
                            self.held_work_preview["status"] = "notes_unavailable"
                    elif kind in {"error", "cancelled"} and preview["data"]["content"]:
                        preview["status"] = kind
                        if self.held_work_preview and self.held_work_preview["job"] is event["job"]:
                            self.held_work_preview["status"] = kind
                    else:
                        self.work_preview = None
            if kind == "unchanged" or event.get("duplicate"):
                # Reaffirm an unchanged in-flight image after a minor task edit,
                # without creating another output/history entry.
                latest = getattr(self, "visual_output", None)
                visual = getattr(self.coordinator, "category_results", {}).get("visual")
                if (event["job"].lane == "visual" and visual and latest and latest.session_id == self.context.session_id and not self.demo):
                    self.image_worker.submit(visual, self.context.session_id, self.context.task_revision)
                self.status.setStringValue_("Keeping the current answer. " + self.coordinator.last_refresh_reason[:280])
                self.refresh_passive_views()
                if work_preview_changed:
                    self.render_response()
                return
            if kind == "result":
                if self.output_text().selectedRange().length:
                    self.browser.freeze()
                job = event["job"]
                entry = self.output_history.append(
                    event["response"], identity=job.request_id + ":" + job.lane,
                    session_id=job.snapshot.session_id, goal=job.snapshot.goal,
                    lane=job.lane, sources=job.snapshot.observations,
                )
                self.browser.ingest(entry)
                if event["response"]._delivery_notes:
                    self.delivery_diagnostics.append({"request_id": job.request_id, "lane": job.lane,
                                                      "adjustments": event["response"]._delivery_notes})
                if self.held_work_preview and self.browser.active_key == GUIDANCE:
                    self.browser.current.cursor = self.held_work_preview["cursor"]
                    self.browser.freeze()
                if any(a.kind in {"image", "diagram"} for a in event["response"].artifacts):
                    self.visual_output = entry
                self.notice_text = " ".join(note.get("message", "") for note in event["response"]._delivery_notes if note.get("message"))[:350]
                if job.lane == "visual" and not self.demo:
                    self.image_worker.submit(event["response"], job.snapshot.session_id, job.snapshot.task_revision)
                self.render_response()
                self.status.setStringValue_(f"{job.lane.capitalize()} response · {event['elapsed']:.1f}s · context {job.snapshot.revision}.")
            elif kind == "error":
                self.archive_partial_output(event)
                self.delivery_diagnostics.append({"request_id": event["job"].request_id,
                                                  "lane": event["job"].lane, "error": event["message"]})
                self.notice_text = event["message"][:350]
                self.render_response()
                self.status.setStringValue_(event["job"].lane.capitalize() + ": " + event["message"])
            elif kind == "cancelled":
                self.archive_partial_output(event)
                self.render_response()
        elif kind == "notice":
            self.status.setStringValue_(event["message"])
            self.notice_text = event["message"][:350]
            self.relayout()
            self.update_activity()

    @objc.python_method
    def accept_image(self, event):
        job = event["job"]
        if (event.get("cancelled") or job.token.event.is_set() or job.session_id != self.context.session_id
                or job.task_revision != self.context.task_revision):
            return
        latest = getattr(self, "visual_output", None)
        if not latest or latest.session_id != job.session_id:
            return
        artifacts, changed = resolve_image(latest.artifacts, job, event.get("asset"), event.get("error"))
        if not changed:
            return
        if self.output_text().selectedRange().length:
            self.browser.freeze()
        # Publish a new immutable display entry. Older/pinned entries stay exact.
        response = latest.response.model_copy(deep=True)
        response.artifacts = [a for a in artifacts if a.kind in {"image", "diagram"}]
        response.conversation = []
        response.summary = ""
        entry = self.output_history.append(response, session_id=latest.session_id, goal=latest.goal, lane="image",
                                           sources=latest.sources, artifacts=response.artifacts)
        self.browser.ingest(entry)
        self.visual_output = entry
        self.coordinator.image_completed(job, event.get("asset"), event.get("error"))
        update_image_memory(self.context, job, event.get("asset"), event.get("error"))
        if self.coordinator.current:
            self.coordinator.current.artifacts, _ = resolve_image(self.coordinator.current.artifacts, job,
                                                                  event.get("asset"), event.get("error"))
        self.notice_text = event.get("error", "")[:350]
        self.render_response()
        self.status.setStringValue_(event.get("error") or f"Generated image ready · {event['seconds']:.1f}s.")

    @objc.python_method
    def queue_capture_filter(self, event):
        if not self.capture_filter.submit(event, self.capture_generation, self.context.session_id, self.context.goal):
            self.notice_text = "Capture filter is busy. New captured text was withheld; existing assistance stays available."
            if event["type"] != "speech":
                self.screen.invalidate_frame()
            self.relayout()

    @objc.python_method
    def calm_auto_has_eligible_change(self):
        """Question-gated Calm-Auto: auto-trigger only on other-participant questions/directives, code, or new visible prompts."""
        if not self.running:
            return True
        eligible = getattr(self, "calm_auto_eligible_rev", None)
        if eligible is None:
            return True
        return eligible > getattr(self, "calm_auto_triggered_rev", -1)

    @objc.python_method
    def calm_auto_should_wait(self, now):
        """Wait across ASR chunk gaps while another speaker is finishing a question unless primary_user takes the floor."""
        if not self.running:
            return False
        last_other = getattr(self, "last_other_speech_at", 0.0)
        if not last_other:
            return False
        if getattr(self, "last_primary_speech_at", 0.0) > last_other:
            return False
        since_last = now - last_other
        eligible_since = getattr(self, "calm_auto_eligible_since", 0.0) or getattr(self, "auto_speech_burst_start", 0.0) or last_other
        since_eligible = now - eligible_since
        term = getattr(self, "auto_speech_term", "")
        settle = 5.5 if term == "?" else 6.0 if term in {".", "!", "…"} else 6.5
        return since_last < settle and since_eligible < 22.0

    @objc.python_method
    def apply_context_event(self, event):
        version = event.get("capture_filter_version", "")
        if event["type"] == "speech":
            added = self.context.add(
                "speech", event["text"], event["channel"], event["speaker"], at=event["at"], confidence="transcribed",
                capture_filter_version=version, observation_id=event.get("_restored_source_id", ""),
            )
            if added and not event.get("_restored_source_id"):
                if getattr(self, "calm_auto_eligible_rev", None) is None:
                    self.calm_auto_eligible_rev = -1
                now = time.monotonic()
                if event["speaker"] == "primary_user":
                    if not _is_backchannel(event["text"]):
                        self.last_primary_speech_at = now
                elif not _is_backchannel(event["text"]):
                    if (getattr(self, "auto_speech_speaker", "") != "other_people"
                            or now - getattr(self, "last_other_speech_at", 0.0) > 10.0):
                        self.auto_speech_burst_start = now
                        self.auto_speech_burst_text = ""
                    self.auto_speech_last_at = now
                    self.last_other_speech_at = now
                    self.auto_speech_speaker = "other_people"
                    stripped = event["text"].strip()
                    self.auto_speech_term = stripped[-1] if stripped and stripped[-1] in ".?!…" else ""
                    self.auto_speech_burst_text = (getattr(self, "auto_speech_burst_text", "") + " " + stripped).strip()
                    if has_question_or_directive(self.auto_speech_burst_text):
                        if not getattr(self, "calm_auto_eligible_since", 0.0):
                            self.calm_auto_eligible_since = now
                        self.calm_auto_eligible_rev = self.context.evidence_revision
        else:
            if "screen" in event:
                before_rev = self.context.evidence_revision
                text, path = event["screen"]
                reading = event.get("reading")
                self.context.add("screen", text, "screen", image_path=path, confidence="uncertain", at=event.get("at"),
                                         reading=reading, keep_repeats=True, capture_filter_version=version,
                                         interrupting=bool(event.get("_interrupting")),
                                         observation_id=event.get("_restored_source_id", ""))
                if not event.get("_restored_source_id"):
                    if getattr(self, "calm_auto_eligible_rev", None) is None:
                        self.calm_auto_eligible_rev = -1
                    if self.context.evidence_revision > before_rev:
                        code_blocks = (reading.get("code_blocks") if isinstance(reading, dict) else getattr(reading, "code_blocks", None)) or ()
                        has_code = bool(code_blocks)
                        code_sig = "\n---\n".join(
                            normalize_screen(b.get("content", "") if isinstance(b, dict) else getattr(b, "content", ""))
                            for b in code_blocks
                        ) if has_code else ""
                        code_changed = has_code and code_sig != getattr(self, "calm_auto_last_code", "")
                        if code_changed:
                            self.calm_auto_last_code = code_sig
                        prev_prose = getattr(self, "calm_auto_last_prose_screen", "")
                        material = code_changed or (not has_code and meaningful_prose_change(prev_prose, text))
                        added_prose = "" if has_code else added_prose_text(prev_prose, text)
                        if not has_code and material:
                            self.calm_auto_last_prose_screen = text
                        now = time.monotonic()
                        primary_talking = (now - getattr(self, "last_primary_speech_at", 0.0)) < 10.0
                        if code_changed or not self.running:
                            if material or not self.running:
                                if not getattr(self, "calm_auto_eligible_since", 0.0):
                                    self.calm_auto_eligible_since = now
                                self.calm_auto_eligible_rev = self.context.evidence_revision
                        elif not has_code and material and not primary_talking and has_question_or_directive(added_prose):
                            if not getattr(self, "calm_auto_eligible_since", 0.0):
                                self.calm_auto_eligible_since = now
                            self.calm_auto_eligible_rev = self.context.evidence_revision
            if "files" in event:
                if self.context.set_verified_files(event["root"], event["files"]):
                    if not getattr(self, "calm_auto_eligible_since", 0.0):
                        self.calm_auto_eligible_since = time.monotonic()
                    self.calm_auto_eligible_rev = self.context.evidence_revision

    @objc.python_method
    def flush_context(self):
        pending, self.buffered_context = self.buffered_context, []
        for event in pending:
            self.apply_context_event(event)

    @objc.python_method
    def render_response(self):
        self.hold_say_selection()
        self.save_recovery_checkpoint(force=True)
        if not self.debug_mode and self.browser.active_key and self.browser.active_key not in {row[0] for row in self.browser.rows()}:
            key = self.browser.actionable()
            if key:
                self.browser.select_type(key)
            else:
                self.browser.state.active_key = ""
        output = self.browser.visible
        self.displayed_artifacts = output.response.artifacts if output else []
        self.artifact_context = (output.session_id, output.goal) if output else None
        artifact = self.current_artifact()
        self.selected_id = artifact.id if artifact else ""
        self.update_type_list()
        self.refresh_body()
        self.update_navigation_controls()
        self.refresh_say_window()

    @objc.python_method
    def update_type_list(self):
        rows = self.browser.rows(self.debug_mode)
        visible_keys = {row[0] for row in rows}
        known = set(self.browser.state.types) | LIVE_DEBUG.keys()
        for key in list(self.type_buttons):
            if key not in known:
                self.type_buttons.pop(key).removeFromSuperview()
        for key, control in self.type_buttons.items():
            control.setHidden_(key not in visible_keys)
        for key, title, count, status in rows:
            if key not in self.type_buttons:
                control = OutputTypeButton.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 42))
                control.setBordered_(False)
                control.setTarget_(self)
                control.setAction_("chooseOutputType:")
                control.output_key = key
                self.types_canvas.addSubview_(control)
                self.type_buttons[key] = control
            control = self.type_buttons[key]
            control.setTitle_(title + (" …" if status == "pending" else " !" if status == "failed" else ""))
            stream = self.browser.state.types.get(key)
            version = stream.visible or (stream.versions[-1] if stream.versions else None) if stream else None
            artifact = version.artifact if version else None
            kind = artifact.kind if artifact else "image" if stream and stream.status else ""
            heading = title if key in CATEGORY_KEYS else {"code": "Code", "patch": "Changes", "image": "Image", "diagram": "Diagram"}.get(kind, title)
            control.output_heading = heading + (" …" if status == "pending" else " !" if status == "failed" else "")
            control.output_subtitle = artifact.title if artifact and key in CATEGORY_KEYS else title if heading != title else ""
            control.output_selected = key == self.browser.active_key
            control.newer_count = count
            control.setToolTip_(f"{title} · {count} newer version{'s' if count != 1 else ''}. Select to hold this type's viewing position.")
            control.setAccessibilityLabel_(title)
            control.setAccessibilityValue_(f"{count} newer versions" + (", selected" if control.output_selected else ""))
            control.setNeedsDisplay_(True)
        self.relayout()

    @objc.python_method
    def displayed_response(self):
        output = self.browser.visible
        return output.response if output else None

    @objc.python_method
    def refresh_passive_views(self):
        self.hold_say_selection()
        self.refresh_say_window()
        self.hold_selected_work_preview()
        if self.output_text().selectedRange().length:
            self.browser.freeze()
            self.update_navigation_controls()
        self.update_activity()
        if self.browser.active_key in LIVE_DEBUG:
            self.refresh_body()

    @objc.python_method
    def update_activity(self):
        state = "Listening" if self.voice_recording else "Following" if self.running else "Paused"
        if self.coordinator.active_lanes:
            state += " · Working"
        if self.notice_text:
            state = "Needs attention"
        if str(self.activity.stringValue()) != state:
            self.activity.setStringValue_(state)
        self.activity.setToolTip_(self.notice_text or state)

    @objc.python_method
    def update_navigation_controls(self):
        stream = self.browser.current
        index, count = self.browser.position, len(stream.versions) if stream else 0
        self.older.setEnabled_(index > 0)
        self.newer.setEnabled_(0 <= index < count - 1)
        self.latest.setEnabled_(bool(count))
        self.pin.setEnabled_(bool(count))
        self.pin.setTitle_("Unpin" if self.browser.frozen else "Pin")
        self.version_label.setStringValue_(f"{index + 1} / {count} · {'Held' if self.browser.frozen else 'Live'}" if index >= 0 else "")
        render_ok = not self.code_render_error
        self.copy.setEnabled_(self.browser.visible is not None or self.browser.active_key in LIVE_DEBUG)
        self.export.setEnabled_(render_ok and self.browser.visible is not None)
        artifact = self.current_artifact()
        overlay = bool(self.window.ignoresMouseEvents())
        code = bool(artifact and artifact.kind in {"code", "patch"})
        self.annotation.setHidden_(overlay or not code)
        style = language_info(artifact.language, artifact.path)[1] if code else None
        self.annotation.setEnabled_(bool(style))
        self.annotation.setToolTip_("Show teaching notes as ordinary source comments. Gutter numbers refer to source lines."
                                   if style else "This language has no supported comment syntax; clean source is preserved.")
        self.copy_notes.setHidden_(overlay or not code)
        self.copy_notes.setEnabled_(render_ok and bool(style) and bool(artifact and (artifact.kind == "code" or artifact.diff_context)))
        self.copy.setTitle_("Copy patch" if artifact and artifact.kind == "patch" and not artifact.diff_context else "Copy clean")
        preview = self.current_work_preview()
        if preview:
            previous_cursor = self.held_work_preview["cursor"] if self.held_work_preview else stream.cursor
            self.older.setEnabled_(any(version.id == previous_cursor for version in stream.versions))
            self.newer.setEnabled_(bool(self.held_work_preview and (self.work_preview or index < count - 1)))
            self.latest.setEnabled_(True)
            self.pin.setEnabled_(True)
            self.version_label.setStringValue_("Draft · Held" if self.held_work_preview else "Draft · Live")
            self.copy.setTitle_("Copy draft")
            self.copy.setEnabled_(bool(preview["data"]["content"]))
            self.copy_notes.setHidden_(True)
            self.annotation.setHidden_(True)
            self.export.setEnabled_(False)
        elif self.browser.active_key == GUIDANCE and self.work_preview:
            self.latest.setEnabled_(True)
            self.newer.setEnabled_(bool(stream and stream.position == len(stream.versions) - 1))
        self.update_activity()
        if self.browser.active_key == REPLIES and self.say_presentation()[2]:
            self.older.setEnabled_(bool(stream and stream.visible))
            self.newer.setEnabled_(bool(self.held_say_preview and (self.say_preview or stream.newer_count)))
            self.latest.setEnabled_(True)
            self.pin.setEnabled_(True)
            self.version_label.setStringValue_("Draft · Held" if self.held_say_preview else "Draft · Live")
            self.copy.setEnabled_(True)
            self.copy.setTitle_("Copy draft")
            self.export.setEnabled_(False)
        if self.recovered_draft and self.recovered_draft["category"] == self.browser.active_key:
            self.version_label.setStringValue_("Recovered draft · Interrupted")
            self.latest.setEnabled_(True)
            self.copy.setTitle_("Copy recovered text")
            self.copy.setEnabled_(True)
            self.copy_notes.setHidden_(True)
            self.annotation.setHidden_(True)
            self.export.setEnabled_(False)

    @objc.python_method
    def current_work_preview(self):
        for name in ("work_preview", "held_work_preview"):
            candidate = getattr(self, name, None)
            if candidate:
                snapshot = candidate["job"].snapshot
                if snapshot.session_id != self.context.session_id or snapshot.task_revision != self.context.task_revision:
                    setattr(self, name, None)
        if self.browser.active_key != GUIDANCE:
            return None
        preview = self.held_work_preview or (self.work_preview if not self.browser.frozen else None)
        if not preview:
            return None
        snapshot = preview["job"].snapshot
        if snapshot.session_id != self.context.session_id or snapshot.task_revision != self.context.task_revision:
            return None
        if (preview is not self.held_work_preview and preview["job"].token.event.is_set()
                and preview["status"] not in {"error", "cancelled", "response_incomplete"}):
            return None
        return preview

    @objc.python_method
    def hold_selected_work_preview(self, force=False):
        self.current_work_preview()
        if (self.browser.active_key == GUIDANCE and self.displayed_work_preview and not self.held_work_preview
                and (force or self.output_text().selectedRange().length)):
            snapshot = self.displayed_work_preview["job"].snapshot
            if snapshot.session_id != self.context.session_id or snapshot.task_revision != self.context.task_revision:
                return
            self.held_work_preview = {**self.displayed_work_preview, "cursor": self.browser.current.cursor}
            self.browser.freeze()

    @objc.python_method
    def show_frozen_status(self):
        self.status.setStringValue_(f"Selected type held · {self.browser.newer_count} newer versions available. Latest resumes this type.")
        self.update_type_list()
        self.update_navigation_controls()
        self.refresh_say_window()

    @objc.python_method
    def say_presentation(self):
        for name in ("held_say_preview", "say_preview"):
            preview = getattr(self, name, None)
            if preview and (preview["session_id"] != self.context.session_id
                            or preview["task_revision"] != self.context.task_revision
                            or name == "say_preview" and preview.get("job") and preview["job"].token.event.is_set()
                            and preview.get("status") not in {"error", "cancelled"}):
                setattr(self, name, None)
        stream = self.browser.state.types.get(REPLIES)
        preview = self.held_say_preview or (self.say_preview if stream and stream.following else None)
        if preview:
            return preview["text"], preview["identity"], True
        output = stream.visible if stream else None
        if output:
            return "\n\n——————\n\n".join(reply.text for reply in output.response.conversation), output.parent_id, False
        if self.recovered_draft and self.recovered_draft["category"] == REPLIES:
            return self.recovered_draft["text"], "recovered-say", True
        return "No suggested verbal response yet.", "empty", False

    @objc.python_method
    def preserve_interrupted_output(self):
        for preview in (self.say_preview, self.work_preview):
            if preview and preview.get("job") and preview.get("status", "streaming") == "streaming":
                preview["status"] = "cancelled"
                self.archive_partial_output({"type": "cancelled", "job": preview["job"]})

    @objc.python_method
    def archive_partial_output(self, event):
        job = event["job"]
        preview = self.say_preview if job.lane == "quick" else self.work_preview if job.lane == "deep" else None
        if not preview or preview.get("job") is not job:
            return
        data = {"content": preview["text"], "presentation": "text", "complete": False} if job.lane == "quick" else dict(preview["data"])
        if self.practice_log:
            self.practice_log.record("partial_output", {"request_id": job.request_id, "lane": job.lane,
                                                       "status": event["type"], **data},
                                     question_id=self.practice_log.requests.get(job.request_id), persist=False)
        if self.session_archive:
            self.session_archive.record(job.snapshot.session_id, "partial_output", {
                "request_id": job.request_id, "lane": job.lane, "task_revision": job.snapshot.task_revision,
                "status": event["type"], **data})
        self.trace.record("partial_output_retained", request_id=job.request_id, session_id=job.snapshot.session_id,
                          lane=job.lane, result_chars=len(data["content"]))

    @objc.python_method
    def hold_say_selection(self, force=False):
        companion = self.say_window
        selected = bool(self.browser.active_key == REPLIES and hasattr(self, "body") and self.body.selectedRange().length)
        selected = selected or bool(companion and companion.window.isVisible() and companion.text.selectedRange().length)
        if not force and not selected:
            return
        stream = self.browser.state.types.get(REPLIES)
        if stream is None:
            return
        if stream.following and self.say_preview and self.say_presentation()[2]:
            self.held_say_preview = dict(self.say_preview)
        stream.following = False
        self.browser.state.auto_pick = False

    @objc.python_method
    def refresh_say_window(self):
        if self.say_window:
            text, identity, draft = self.say_presentation()
            stream = self.browser.state.types.get(REPLIES)
            state = "Live" if stream and stream.following else "Held"
            preview = self.held_say_preview or self.say_preview
            if draft and preview and preview.get("status") in {"error", "cancelled"}:
                state = "Interrupted"
            title = "Say · " + state + (" draft" if draft else "") + " · Over The Shoulder Coder"
            if self.say_window.window.title() != title:
                self.say_window.window.setTitle_(title)
            self.say_window.present(text, identity)

    @objc.python_method
    def set_say_window_visible(self, visible):
        self.settings.say_window_visible = bool(visible)
        stream = self.browser.state.types.get(REPLIES)
        if visible:
            self.browser.visible_keys.add(REPLIES)
            if stream and (stream.cursor is None or stream.following):
                stream.following = True
                if stream.versions:
                    stream.cursor = stream.versions[-1].id
            if self.say_window and not self.overlay_hidden:
                self.say_window.window.deminiaturize_(None)
                self.say_window.window.orderFrontRegardless()
        else:
            self.browser.visible_keys.discard(REPLIES)
            if stream and self.browser.active_key != REPLIES:
                stream.following = False
            if self.say_window:
                self.say_window.window.orderOut_(None)
        self.controls["say_window"].setState_(int(bool(visible)))
        if getattr(self, "say_window_menu_item", None):
            self.say_window_menu_item.setState_(int(bool(visible)))
        self.refresh_say_window()
        self.save_recovery_checkpoint(force=True)

    def toggleSayWindow_(self, sender):
        self.set_say_window_visible(not self.settings.say_window_visible)

    @objc.python_method
    def current_artifact(self):
        return self.browser.visible.artifact if self.browser.visible else None

    @objc.python_method
    def reply_text(self, debug=False):
        output = self.browser.visible
        if not output:
            return ""
        sources = {source.id: source for source in output.sources}
        rows = []
        for reply in output.response.conversation:
            text = reply.text
            if debug:
                source = sources.get(reply.source_id)
                who = {"primary_user": "You", "other_people": "Other person", "uncertain": "Uncertain speaker"}.get(source.speaker, "Context") if source else "Context"
                text = f"{who}: {source.text if source else 'Earlier conversation'}\n\n{reply.action.capitalize()}\n{text}\n\n{reply.artifact_effect}"
            rows.append(text)
        return "\n\n——————\n\n".join(rows)

    @objc.python_method
    def refresh_body(self):
        key = self.browser.active_key
        if self.recovered_draft and self.recovered_draft["category"] == key:
            for view in (self.graph_scroll, self.image_scroll, self.code_scroll, self.code_info):
                view.setHidden_(True)
            self.body_scroll.setHidden_(False)
            self.output_title.setStringValue_(self.recovered_draft["title"] + " · Interrupted draft")
            retain_text(self.body, self.recovered_draft["text"])
            return
        preview = self.current_work_preview()
        self.displayed_work_preview = preview
        if preview:
            data = preview["data"]
            self.browser.state.auto_pick = False
            for view in (self.graph_scroll, self.image_scroll, self.code_scroll, self.code_info):
                view.setHidden_(True)
            self.body_scroll.setHidden_(False)
            state = "Held draft" if self.held_work_preview else "Draft"
            if preview["status"] == "notes_unavailable":
                state += " · teaching notes unavailable"
            elif preview["status"] == "response_incomplete":
                state += " · complete code, unfinished response"
            elif preview["status"] in {"error", "cancelled"}:
                state += " · interrupted"
            elif preview["status"] == "finished":
                state += " · use Latest for the completed answer"
            else:
                if data["presentation"] == "code" and data["complete"]:
                    ann = data.get("annotation_count", 0)
                    tot = data.get("total_lines", 0)
                    state += f" · code ready (notes {ann}/{tot})" if ann and tot else " · code ready"
                else:
                    state += " · finishing response" if data["complete"] else " · generating"
            self.output_title.setStringValue_(data["title"] + " · " + state)
            if data["presentation"] == "code":
                try:
                    document, compared = draft_document(preview["job"].snapshot, data, comments=bool(self.annotation.state()))
                    self.code_text.set_document(document, data.get("language", ""), data.get("path", ""))
                    self.body_scroll.setHidden_(True)
                    self.code_scroll.setHidden_(False)
                    self.code_info.setHidden_(False)
                    self.code_info.setStringValue_((data.get("path", "") + " · " if data.get("path") else "") +
                                                  ("Old / New lines · − removed · + added" if compared else "Code draft"))
                    self.relayout()
                    return
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    self.delivery_diagnostics.append({"reason": "draft_render_fallback", "error": str(error)})
            body_content = clean_inline_markdown(format_readable_tables(data["content"])) if data["presentation"] == "text" else data["content"]
            retain_text(self.body, body_content)
            font = (A.NSFont.monospacedSystemFontOfSize_weight_(14, A.NSFontWeightRegular)
                    if data["presentation"] in {"code", "json"} else A.NSFont.systemFontOfSize_(15))
            current_font = self.body.font()
            if not current_font or current_font.fontName() != font.fontName() or current_font.pointSize() != font.pointSize():
                self.body.setFont_(font)
            return
        stream = self.browser.current
        response = self.displayed_response()
        artifact = self.current_artifact()
        self.code_render_error = ""
        self.output_title.setStringValue_(stream.label if stream else LIVE_DEBUG.get(key, "Ready"))
        show_diagram = bool(artifact and artifact.kind == "diagram")
        show_image = False
        image_error = ""
        if artifact and artifact.kind == "image":
            try:
                data = json.loads(artifact.content)
                path = image_path(data)
                if self.loaded_image_id != data["asset_id"]:
                    picture = A.NSImage.alloc().initWithContentsOfFile_(str(path))
                    if not picture:
                        raise ValueError("Generated image could not be decoded")
                    self.image_view.setImage_(picture)
                    self.loaded_image_id = data["asset_id"]
                show_image = True
                self.relayout()
            except (ValueError, OSError, AttributeError) as error:
                image_error = "Image unavailable. " + str(error)
        self.graph_scroll.setHidden_(not show_diagram)
        self.image_scroll.setHidden_(not show_image)
        show_code = bool(artifact and artifact.kind in {"code", "patch"})
        self.code_scroll.setHidden_(not show_code)
        self.code_info.setHidden_(not show_code)
        self.body_scroll.setHidden_(show_diagram or show_image or show_code)
        if show_code:
            title = artifact.title if self.debug_mode else clean_inline_markdown(artifact.title)
            self.output_title.setStringValue_(title)
            self.output_title.setToolTip_(title)
            self.render_code(artifact)
            return
        if key == CONTEXT and self.debug_mode:
            review = self.coordinator.last_refresh_reason
            text = ("Latest answer-refresh decision\n" + review + "\n\n" if review else "")
            text += "Working context\n\n" + "\n\n".join(
                f"{item.kind} · {item.basis} · {', '.join(item.source_ids)}\n{item.text}"
                for item in self.context.context_items.values()
            ) + "\n\nCaptured observations\n\n" + "\n\n".join(
                f"{o.id} · {o.channel} · {o.speaker} · {o.confidence}\n{o.text}" for o in self.context.observations)
        elif key == FILES and self.debug_mode:
            text = "Observed fragments (not complete files)\n\n" + "\n\n".join(
                f"{path} · line {fragment.first_line or '?'}\n{fragment.content}"
                for path, fragments in self.context.files.items() for fragment in fragments)
            text += "\n\nSelected project files\n" + "\n".join(
                f"{path} ({len(content.splitlines())} lines)" for path, content in self.context.verified_files.items())
        elif key == EVENTS and self.debug_mode:
            text = "Accepted output events\n\n" + "\n\n".join(
                entry.title() + "\n" + json.dumps(entry.response.model_dump(), ensure_ascii=False, indent=2)
                for entry in reversed(self.output_history.entries))
            if self.delivery_diagnostics:
                text += "\n\nDelivery diagnostics\n\n" + json.dumps(list(self.delivery_diagnostics), ensure_ascii=False, indent=2)
        elif key == REPLIES:
            text = self.reply_text(True) if self.debug_mode else self.say_presentation()[0]
            if not self.debug_mode and self.say_presentation()[2]:
                preview = self.held_say_preview or self.say_preview
                state = "Interrupted draft" if preview and preview.get("status") in {"error", "cancelled"} else "Draft"
                self.output_title.setStringValue_("Say · " + state)
        elif artifact:
            prefix = ""
            if artifact.kind in {"code", "patch"}:
                basis = {"example": "Example code", "observed_fragment": "Partial observed code", "verified_file": "Proposed change", "discussion": "Suggested code"}[artifact.basis]
                if digest(artifact.model_dump()) in self.restored_artifact_keys and artifact.basis == "verified_file":
                    current = self.context.verified_files.get(artifact.path)
                    original = self.coordinator.artifact_bases.get(digest(artifact.model_dump()), {}).get("base_hash")
                    basis = "Saved proposal · base confirmed" if current is not None and digest(current) == original else "Saved proposal · current base unconfirmed"
                prefix = basis + (" · " + artifact.path if artifact.path else "") + "\n\n"
            if self.debug_mode:
                prefix += f"Basis: {artifact.basis}\nSources: {', '.join(artifact.source_ids)}\n\n"
            if artifact.kind == "diagram":
                self.graph.artifact = artifact
                self.relayout()
            rendered = artifact.annotated_text() if self.annotation.state() or artifact.kind in {"structured", "image"} else artifact.clean_text()
            if artifact.kind in {"explanation", "checklist", "structured"} and response:
                for item in response.artifacts:
                    if item is not artifact and item.id != "_assistance_plan" and item.kind in {"explanation", "checklist", "structured"}:
                        rendered += "\n\n" + item.title + "\n" + item.annotated_text()
            text = prefix + (image_error + "\n\n" + rendered if image_error else rendered)
        elif response:
            text = (response.task + "\n\n" if key == DETAILS else "") + response.summary
            if response.open_questions:
                text += "\n\n" + "\n".join(response.open_questions)
        elif stream and stream.status:
            text = "The image is being created. Other outputs remain available." if stream.status == "pending" else "Image generation failed. Check Settings or ask Help now to retry."
            visual = self.coordinator.category_results.get("visual") if key == VISUAL else None
            if visual:
                for proposal in visual.artifacts:
                    if proposal.kind == "image":
                        text += "\n\n" + proposal.annotated_text()
            if self.debug_mode and stream.error:
                text += "\n\n" + stream.error
        else:
            text = {VISUAL: "No visualization is needed yet.", GUIDANCE: "Press Help now for the current answer or code. Start following to keep it updated."}.get(key, "Press Help now or Start following to get assistance.")
        if not self.debug_mode and not (artifact and artifact.kind in {"code", "patch"}):
            text = clean_inline_markdown(format_readable_tables(text))
        retain_text(self.body, text)
        self.body.setFont_(A.NSFont.monospacedSystemFontOfSize_weight_(14, A.NSFontWeightRegular) if artifact and artifact.kind in {"code", "patch"} or self.debug_mode else A.NSFont.systemFontOfSize_(15))

    @objc.python_method
    def render_code(self, artifact):
        try:
            document = artifact_document(artifact, comments=bool(self.annotation.state()))
            response = self.displayed_response()
            for item in response.artifacts if response else []:
                if item is not artifact and item.id != "_assistance_plan" and item.kind in {"explanation", "checklist", "structured"}:
                    note_text = item.annotated_text() if self.debug_mode or item.kind == "structured" else clean_inline_markdown(format_readable_tables(item.annotated_text()))
                    note_title = item.title if self.debug_mode else clean_inline_markdown(item.title)
                    document.rows.extend([CodeRow("", "note"), CodeRow(note_title, "note"),
                                          *[CodeRow(line, "note") for line in note_text.splitlines()]])
        except (ValueError, TypeError, KeyError) as error:
            self.code_render_error = str(error)
            self.delivery_diagnostics.append({"artifact_id": artifact.id, "reason": "code_render_fallback", "error": str(error)})
            document = CodeDocument(rows=[CodeRow(line, "code") for line in artifact.content.splitlines()], first_line=None)
        self.code_text.set_document(document, artifact.language, artifact.path)
        basis = {"example": "Example", "observed_fragment": "Observed excerpt", "verified_file": "Selected project snapshot", "discussion": "Suggested code"}[artifact.basis]
        if artifact.basis == "verified_file" and digest(artifact.model_dump()) in self.restored_artifact_keys:
            current = self.context.verified_files.get(artifact.path)
            original = self.coordinator.artifact_bases.get(digest(artifact.model_dump()), {}).get("base_hash")
            basis = "Saved snapshot · base confirmed" if current is not None and digest(current) == original else "Saved snapshot · current base unconfirmed"
        numbering = "Old / New lines" if document.diff else "Source lines"
        if document.first_line is None:
            numbering += " · excerpt-relative"
        info = (artifact.path + " · " if artifact.path else "") + basis + " · " + numbering
        if document.diff:
            info += f" · −{document.removed} removed · +{document.added} added"
        if self.debug_mode:
            info += " · Sources: " + ", ".join(artifact.source_ids)
        self.code_info.setStringValue_(info)
        self.code_info.setToolTip_("Teaching comments have no source line number and are not included in the clean patch.")
        self.relayout()

    def changeView_(self, sender):
        # Kept as the annotation checkbox action; selecting a type is explicit.
        self.refresh_body()

    def chooseOutputType_(self, sender):
        if self.browser.select_type(sender.output_key):
            self.show_selected_output()

    def toggleComposer_(self, sender):
        self.composer_open = not self.composer_open
        self.controls["task"].setTitle_("Close task" if self.composer_open else "Task…")
        self.relayout()

    def toggleDebug_(self, sender):
        self.set_debug(not self.debug_mode)

    @objc.python_method
    def set_debug(self, enabled):
        self.debug_mode = enabled
        self.controls["debug"].setState_(int(enabled))
        if not enabled and self.browser.active_key not in {row[0] for row in self.browser.rows()}:
            key = self.browser.actionable()
            if key:
                self.browser.select_type(key)
            else:
                self.browser.state.active_key = ""
        self.render_response()
        for scroll in (self.body_scroll, self.graph_scroll, self.image_scroll):
            scroll.reflectScrolledClipView_(scroll.contentView())

    def togglePin_(self, sender):
        if self.browser.frozen:
            self.resume_selected_output()
        else:
            if self.browser.active_key == REPLIES:
                self.hold_say_selection(force=True)
            self.hold_selected_work_preview(force=True)
            self.browser.freeze()
            self.show_frozen_status()

    @objc.python_method
    def show_selected_output(self):
        self.recovered_draft = None
        self.current_work_preview()
        if self.browser.active_key == GUIDANCE and not self.browser.current.versions and not self.held_work_preview:
            self.browser.resume()
        self.body.setSelectedRange_((0, 0))
        self.code_text.setSelectedRange_((0, 0))
        for scroll in (self.body_scroll, self.code_scroll, self.graph_scroll, self.image_scroll):
            clip = scroll.contentView()
            beginning = clip.constrainBoundsRect_(NSMakeRect(-1_000_000, -1_000_000, clip.bounds().size.width, clip.bounds().size.height))
            clip.scrollToPoint_(beginning.origin)
        self.render_response()
        for scroll in (self.body_scroll, self.code_scroll, self.graph_scroll, self.image_scroll):
            scroll.reflectScrolledClipView_(scroll.contentView())

    def olderOutput_(self, sender):
        if self.browser.active_key == REPLIES and self.held_say_preview:
            self.held_say_preview = None
            self.browser.freeze()
            self.show_selected_output()
            return
        if self.current_work_preview():
            cursor = self.held_work_preview["cursor"] if self.held_work_preview else self.browser.current.cursor
            if not any(version.id == cursor for version in self.browser.current.versions):
                return
            self.held_work_preview = None
            self.browser.current.cursor = cursor
            self.browser.freeze()
            self.show_selected_output()
            return
        if self.browser.move(-1):
            self.show_selected_output()

    def newerOutput_(self, sender):
        if self.browser.active_key == REPLIES and self.held_say_preview:
            self.held_say_preview = None
        stream = self.browser.current
        if self.browser.active_key == GUIDANCE and self.held_work_preview:
            if stream.position + 1 < len(stream.versions):
                self.held_work_preview = None
                self.browser.move(1)
                self.show_selected_output()
            elif self.work_preview:
                self.resume_selected_output()
            return
        if self.browser.active_key == GUIDANCE and self.work_preview and stream and stream.position == len(stream.versions) - 1:
            self.resume_selected_output()
            return
        if self.browser.move(1):
            self.show_selected_output()

    def latestOutput_(self, sender):
        self.held_say_preview = None
        if self.say_window:
            self.say_window.text.setSelectedRange_((0, 0))
        self.browser.resume_type(REPLIES)
        self.resume_selected_output()

    @objc.python_method
    def resume_selected_output(self):
        if self.browser.active_key == GUIDANCE:
            self.held_work_preview = None
        elif self.browser.active_key == REPLIES:
            self.held_say_preview = None
            if self.say_window:
                self.say_window.text.setSelectedRange_((0, 0))
        self.browser.resume()
        self.show_selected_output()

    @objc.python_method
    def copy_text(self, explained=False):
        if self.browser.active_key == REPLIES and not self.debug_mode:
            return self.say_presentation()[0]
        if self.recovered_draft and self.recovered_draft["category"] == self.browser.active_key:
            return self.recovered_draft["text"]
        preview = self.current_work_preview()
        if preview:
            return preview["data"]["content"]
        artifact = self.current_artifact()
        if artifact:
            if self.code_render_error:
                return artifact.content
            if artifact.kind == "patch" and artifact.diff_context:
                if explained:
                    return commented_code(artifact.diff_context.after, artifact.diff_context.annotations,
                                          language=artifact.language, path=artifact.path, first_line=artifact.diff_context.first_line)
                return artifact.diff_context.after
            return artifact.annotated_text() if explained else artifact.clean_text()
        if self.browser.active_key == REPLIES:
            return self.reply_text(debug=explained)
        response = self.displayed_response()
        if response and self.browser.active_key == GUIDANCE:
            return response.summary + ("\n\n" + "\n".join(response.open_questions) if response.open_questions else "")
        return str(self.body.string())

    def copyClean_(self, sender):
        preview = self.current_work_preview()
        if preview:
            pasteboard = A.NSPasteboard.generalPasteboard()
            pasteboard.clearContents()
            pasteboard.setString_forType_(preview["data"]["content"], A.NSPasteboardTypeString)
            note = "teaching notes are unavailable." if preview["status"] == "notes_unavailable" else "response still finishing."
            if preview["status"] in {"response_incomplete", "error", "cancelled"}:
                note = "response was interrupted; received text preserved."
            self.status.setStringValue_("Draft copied · " + note)
            return
        pasteboard = A.NSPasteboard.generalPasteboard()
        artifact = self.current_artifact()
        if artifact and artifact.kind == "image":
            try:
                picture = A.NSImage.alloc().initWithContentsOfFile_(str(image_path(json.loads(artifact.content))))
                pasteboard.clearContents()
                pasteboard.writeObjects_([picture])
                self.status.setStringValue_("Generated image copied.")
            except (ValueError, OSError) as error:
                self.status.setStringValue_(str(error))
                self.notice_text = str(error)[:350]
                self.relayout()
            return
        pasteboard.clearContents()
        pasteboard.setString_forType_(self.copy_text(), A.NSPasteboardTypeString)
        self.status.setStringValue_("Clean artifact copied. Teaching annotations are separate.")

    def copyExplained_(self, sender):
        if self.current_work_preview():
            self.status.setStringValue_("Teaching comments become available with the completed answer.")
            return
        pasteboard = A.NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        pasteboard.setString_forType_(self.copy_text(explained=True), A.NSPasteboardTypeString)
        self.status.setStringValue_("Code with ordinary teaching comments copied.")

    def taskDetails_(self, sender):
        self.pause()
        self.task_details_window = TaskDetails.alloc().initWithController_(self)
        self.task_details_window.window.makeKeyAndOrderFront_(None)

    def practice_(self, sender):
        from otsc.practice_window import PracticeWindow

        try:
            if self.practice_window is None:
                self.practice_window = PracticeWindow.alloc().initWithController_(self)
            self.practice_window.refresh()
            self.practice_window.window.makeKeyAndOrderFront_(None)
        except (OSError, ValueError) as error:
            self.status.setStringValue_("Practice could not be opened: " + redact(str(error))[:240])

    @objc.python_method
    def refresh_practice(self, notice=""):
        state = getattr(self, "practice", None)
        control = getattr(self, "controls", {}).get("practice")
        if control:
            control.setTitle_(f"Practice {state.cursor}" if state and state.active else "Practice…")
            control.setToolTip_("M3 sends the next prepared prompt during practice." if state and state.active
                                else "Prepared practice sessions, advanced at your own pace.")
        panel = getattr(self, "practice_window", None)
        if panel:
            if notice:
                panel.notice = notice
            panel.refresh()

    @objc.python_method
    def practice_answers_ready(self):
        state = getattr(self, "practice", None)
        return not (state and state.active and (not state.cursor or getattr(self, "practice_pending", None)))

    @objc.python_method
    def store_practice_record(self, row):
        if self.session_archive and not self.demo and self.settings.local_session_memory:
            self.session_archive.record(self.context.session_id, "practice", row)

    @objc.python_method
    def start_practice(self, deck):
        if self.practice and self.practice.active:
            self.refresh_practice("Finish the current practice before starting another.")
            return
        state = PracticeState(deck=deck.model_copy(deep=True))
        self.newTask_(None)
        self.context.set_repo("")
        self.practice = state
        state.session_ids.append(self.context.session_id)
        self.practice_log = PracticeLog(state, self.store_practice_record)
        self.practice_last_click = -1.0
        if deck.setup:
            self.start_task_setup(deck.setup, new_task=False)
        else:
            self.context.set_goal(deck.task_goal())
        self.goal.setStringValue_(self.context.goal)
        self.practice_log.record("started", {"deck_id": deck.id, "title": deck.title})
        self.checkpoint_if_enabled(force=True)
        self.refresh_practice("Practice ready. Start following when ready; M3 or Next question sends the first prompt.")

    def practiceNext_(self, sender):
        self.queue_practice_prompt("question")

    @objc.python_method
    def send_practice_card(self, card_id):
        if not self.practice or not self.practice.active:
            return
        card = next((c for c in self.practice.available_cards() if c.id == card_id), None)
        if card is None:
            return
        previous = self.practice.sent_card(card_id)
        if previous:
            if self.practice_window:
                self.practice_window.note = card.label + " (already sent)\n" + previous.text
            self.refresh_practice("Showing the existing fact; no new model request.")
        else:
            self.queue_practice_prompt(card.kind, card_id=card_id)

    def practiceFinish_(self, sender):
        if self.interviewer_token:
            self.cancel_practice_prompt()
            self.practice_last_click = -1
        self.queue_practice_prompt("closing")

    @objc.python_method
    def queue_practice_prompt(self, kind, card_id=""):
        if not self.practice or not self.practice.active or self.practice_pending:
            return
        now = time.monotonic()
        if now - self.practice_last_click < .4:
            return
        try:
            pending = self.practice.prepare(kind, card_id=card_id)
        except ValueError as error:
            self.refresh_practice(str(error))
            return
        self.practice_last_click = now
        self.capture_practice_view("before_" + kind)
        self.practice_pending = pending, self.context.session_id
        self.practice_log.record("requested", {"prompt_id": pending.prompt_id, "kind": kind,
                                               "clicked_at": pending.clicked_at}, question_id=pending.question_id)
        self.refresh_practice()
        self.helpNow_(None)

    @objc.python_method
    def cancel_practice_prompt(self):
        if getattr(self, "interviewer_token", None):
            self.interviewer_token.cancel()
            self.interviewer_token = None
        if getattr(self, "practice_pending", None):
            if getattr(self, "practice_log", None):
                self.practice_log.record("pending_cancelled", {"prompt_id": self.practice_pending[0].prompt_id})
            self.practice_pending = None

    @objc.python_method
    def commit_practice_prompt(self):
        pending, session_id = self.practice_pending
        if not self.practice or not self.practice.active or session_id != self.context.session_id:
            self.cancel_practice_prompt()
            return False
        if self.practice.deck.interviewer and pending.kind == "question" and not pending.text:
            self.start_interviewer_turn(pending)
            return False
        self.practice_pending = None
        # Flush earlier candidate speech before inserting the new conversational turn.
        at = max(self.context.clock(), max((o.at for o in self.context.observations), default=0))
        observation = self.context.add("note", pending.text, "typed", "other_people", at=at,
                                       observation_id=pending.id, task_edit=False)
        if observation is None:
            self.refresh_practice("The question could not be added; it has not advanced.")
            return False
        delivered = self.practice.commit(pending, at)
        self.practice_log.record("delivered", delivered.model_dump(), question_id=delivered.question_id, at=at)
        if self.practice_window:
            self.practice_window.note = "" if delivered.kind == "question" else delivered.text
        if delivered.kind == "closing":
            self.pause()
            self.practice_log.record("finished", {"questions_sent": self.practice.cursor})
            try:
                save_session(self.make_checkpoint())
            except (OSError, ValueError) as error:
                self.refresh_practice("Practice ended; session save failed: " + redact(str(error))[:180])
            self.export_practice_review(open_review=False)
            self.refresh_practice("Practice finished. M3 is Context again; following is paused.")
            return False
        # This is a deliberate transition to live assistance for the new prompt.
        self.held_work_preview = self.held_say_preview = None
        self.body.setSelectedRange_((0, 0))
        self.code_text.setSelectedRange_((0, 0))
        if self.say_window:
            self.say_window.text.setSelectedRange_((0, 0))
        self.browser.resume_type(WORK)
        self.browser.resume_type(SAY)
        self.show_selected_output()
        self.checkpoint_if_enabled(force=True)
        self.refresh_practice("Partner turn ready. Respond when you’re ready." if self.practice.deck.interviewer
                              else "Question sent. Speak, code and read at your own pace.")
        return True

    @objc.python_method
    def start_interviewer_turn(self, pending):
        if self.interviewer_token:
            return
        if self.demo:
            self.cancel_practice_prompt()
            self.refresh_practice("Open Practice in the ordinary app to use the role-play partner.")
            return
        state = self.practice.model_copy(deep=True)
        dialogue = state.interviewer_dialogue()
        if dialogue and dialogue[-1]["speaker"] != "candidate":
            self.cancel_practice_prompt()
            self.refresh_practice("Speak your answer or add it as You, then press Next question.")
            return
        model = self.runtime_settings().deep.model_copy(update={"send_images": False})
        if model.provider == "disabled":
            self.cancel_practice_prompt()
            self.refresh_practice("Select a text model for Code & Answers to run the role-play partner.")
            return
        token = self.interviewer_token = Cancellation()
        provider = provider_for(model, self.credentials)
        session_id = self.context.session_id
        elapsed = max(0, pending.clicked_at - state.deliveries[0].at - state.interview_pause_seconds) if state.deliveries else 0
        progress = Progress(lambda _: None, self.trace, lane="interviewer", session_id=session_id, request_id=pending.id)

        def generate():
            event = {"type": "practice_interviewer_ready", "token": token, "session_id": session_id}
            try:
                event["text"] = state.generate_question(provider, token, progress, elapsed_seconds=elapsed)
            except Exception as error:
                event["error"] = redact(str(error))[:240]
            self.events.put(event)

        self.refresh_practice()
        threading.Thread(target=generate, name="otsc-practice-interviewer", daemon=True).start()

    @objc.python_method
    def finish_interviewer_turn(self, event):
        if (event["token"] is not self.interviewer_token or not self.practice_pending
                or event["session_id"] != self.context.session_id):
            return
        self.interviewer_token = None
        if event.get("error") or not event.get("text"):
            self.cancel_practice_prompt()
            self.refresh_practice("Role-play partner could not respond. Press Next to retry. " + event.get("error", ""))
            return
        pending, session_id = self.practice_pending
        self.practice_pending = pending.model_copy(update={"text": event["text"]}), session_id
        if self.commit_practice_prompt():
            self.coordinator.request(manual=True)

    def practiceMark_(self, sender):
        self.capture_practice_view("issue", explicit=True)
        self.checkpoint_if_enabled(force=True)
        self.refresh_practice("Current question and visible output marked for review.")

    @objc.python_method
    def practice_visible_text(self, text, scroll):
        layout, container = text.layoutManager(), text.textContainer()
        rect, origin = scroll.documentVisibleRect(), text.textContainerOrigin()
        rect = NSMakeRect(max(0, rect.origin.x - origin.x), max(0, rect.origin.y - origin.y), rect.size.width, rect.size.height)
        layout.ensureLayoutForBoundingRect_inTextContainer_(rect, container)
        glyphs = layout.glyphRangeForBoundingRect_inTextContainer_(rect, container)
        characters, _ = layout.characterRangeForGlyphRange_actualGlyphRange_(glyphs, None)
        return str(text.textStorage().attributedSubstringFromRange_(characters).string())

    @objc.python_method
    def capture_practice_view(self, reason, *, explicit=False):
        if not self.practice or not self.practice.current or not self.practice_log:
            return
        try:
            main_text = ""
            if not self.code_scroll.isHidden():
                clip = self.code_scroll.contentView().bounds()
                visible = [row for row, box in self.code_text.visible_row_rects()
                           if box.origin.y + box.size.height > clip.origin.y and box.origin.y < clip.origin.y + clip.size.height]
                main_text = "\n".join(f"{r.marker} {r.new_line or r.old_line or ''} | {r.text}" for r in visible)
            elif not self.body_scroll.isHidden():
                main_text = self.practice_visible_text(self.body, self.body_scroll)
            preview = self.current_work_preview()
            work_id = (preview["job"].request_id + ":deep" if preview else
                       self.browser.visible.parent_id if self.browser.visible else "")
            value = {"reason": reason, "category": self.browser.active_key, "main_title": str(self.output_title.stringValue()),
                     "main_visible_text": main_text, "main_held": self.browser.frozen, "main_identity": work_id,
                     "main_window_visible": bool(self.window.isVisible()), "say_identity": self.say_presentation()[1],
                     "say_window_visible": bool(self.say_window and self.say_window.window.isVisible()),
                     "say_held": not self.browser.state.types[SAY].following,
                     "say_visible_text": self.practice_visible_text(self.say_window.text, self.say_window.scroll) if self.say_window else ""}
            if explicit or self.settings.local_session_memory:
                directory = practice_directory(self.practice)
                prefix = "views/" + uuid4().hex
                self.save_view_image(directory / (prefix + "-work.png"))
                value["main_image"] = prefix + "-work.png"
                if self.say_window:
                    root = self.say_window.root
                    bitmap = root.bitmapImageRepForCachingDisplayInRect_(root.bounds())
                    root.cacheDisplayInRect_toBitmapImageRep_(root.bounds(), bitmap)
                    private_write(directory / (prefix + "-say.png"), bytes(bitmap.representationUsingType_properties_(A.NSBitmapImageFileTypePNG, {})))
                    value["say_image"] = prefix + "-say.png"
            self.practice_log.record("view", value)
        except Exception as error:
            self.practice_log.record("view_error", {"error_type": type(error).__name__, "reason": reason})

    @objc.python_method
    def record_practice_presentation(self, lane, job):
        self.record_practice_visible()

    @objc.python_method
    def record_practice_visible(self):
        log = self.practice_log
        if not log:
            return
        identities = []
        if ((self.say_window and self.say_window.window.isVisible())
                or (self.window.isVisible() and self.browser.active_key == SAY)):
            identities.append(self.say_presentation()[1])
        if self.window.isVisible() and self.browser.active_key == WORK:
            preview = self.current_work_preview()
            identities.append(preview["job"].request_id + ":deep" if preview else
                              self.browser.visible.parent_id if self.browser.visible else "")
        for identity in identities:
            request_id, _, lane = identity.rpartition(":")
            key = request_id, lane
            if key not in log.first_readable or key in log.first_presented:
                continue
            log.first_presented.add(key)
            log.record("first_visible", {"request_id": request_id, "lane": lane},
                       question_id=log.requests.get(request_id))

    def practiceReview_(self, sender):
        self.capture_practice_view("review", explicit=True)
        self.export_practice_review(open_review=True)

    @objc.python_method
    def export_practice_review(self, *, open_review):
        if not self.practice or not self.practice.deliveries or not self.practice_log:
            return
        from otsc.practice_review import export_review

        state = self.practice.model_copy(deep=True)
        rows, omitted = self.practice_log.rows(), self.practice_log.omitted
        self.refresh_practice("Preparing the private review…")
        def write():
            try:
                path = export_review(state, rows, self.trace.events(), omitted=omitted)
                event = {"type": "practice_review_ready", "run_id": state.run_id, "path": str(path), "open": open_review}
            except Exception as error:
                event = {"type": "practice_review_ready", "run_id": state.run_id, "error": redact(str(error))[:180]}
            self.events.put(event)
        threading.Thread(target=write, name="otsc-practice-review", daemon=True).start()

    @objc.python_method
    def make_checkpoint(self):
        document = checkpoint(
            self.context,
            self.coordinator,
            displayed_artifacts=self.displayed_artifacts,
            selected_id=self.selected_id,
            selected_view="Artifact" if self.current_artifact() else "Conversation" if self.browser.active_key == REPLIES else "Context",
            output_history=self.output_history,
            output_browser=self.browser,
            debug_mode=self.debug_mode,
        )
        document.view = self.capture_view_state()
        if self.practice_window:
            self.practice_window.remember()
        document.practice = self.practice.model_copy(deep=True) if self.practice else None
        document.task_setup = self.task_setup.model_copy(deep=True) if self.task_setup else None
        return document

    def saveSession_(self, sender):
        try:
            path = save_session(self.make_checkpoint())
            self.trace.record("session_saved", session_id=self.context.session_id, revision=self.context.revision)
            self.status.setStringValue_("Task session saved locally: " + path.name)
        except (ValueError, OSError):
            self.status.setStringValue_(
                "The task session could not be saved. Check available storage and the session size."
            )

    def saveFilterReview_(self, sender):
        if not self.capture_filter:
            self.status.setStringValue_("The synthetic demo does not collect capture filter traces.")
            return
        directory = Path.home() / "Documents/OTSC Capture Reviews" / (time.strftime("%Y-%m-%d %H-%M-%S") + "-" + uuid4().hex[:4])
        try:
            review = self.capture_filter.export_review(directory)
            A.NSWorkspace.sharedWorkspace().openURL_(A.NSURL.fileURLWithPath_(str(review)))
            self.status.setStringValue_("Capture filter review saved in Documents/OTSC Capture Reviews.")
        except (OSError, ValueError) as error:
            self.status.setStringValue_("Could not save the filter review: " + redact(str(error))[:180])

    def openSession_(self, sender):
        self.pause()
        panel = A.NSOpenPanel.openPanel()
        panel.setCanChooseFiles_(True)
        panel.setCanChooseDirectories_(False)
        panel.setAllowsMultipleSelection_(False)
        from otsc.privacy import app_directory

        directory = app_directory() / "sessions"
        directory.mkdir(exist_ok=True)
        panel.setDirectoryURL_(A.NSURL.fileURLWithPath_(str(directory)))
        if panel.runModal() == A.NSModalResponseOK:
            try:
                self.restore_session(load_session(str(panel.URL().path())))
            except (ValueError, OSError):
                self.status.setStringValue_("This is not a supported task-session file. Existing work has been kept.")

    def resumeLastSession_(self, sender):
        from otsc.privacy import app_directory

        active_checkpoint = "autosave-" + self.context.session_id + ".json"
        paths = [p for p in (app_directory() / "sessions").glob("*.json")
                 if not p.is_symlink() and p.name != active_checkpoint]
        active_directory = getattr(self.options, "recovery_directory", None)
        paths.extend(p for p in (app_directory() / "recovery").glob("*/current.json")
                     if not p.is_symlink() and str(p.parent) != active_directory)
        if not paths:
            self.status.setStringValue_("No saved task session is available yet.")
            return
        try:
            latest = max(paths, key=lambda p: p.stat().st_mtime)
            if latest.parent.parent.name == "recovery":
                from otsc.recovery import load_recovery

                document = load_recovery(latest.parent)
            else:
                document = load_session(latest)
            self.restore_session(document)
        except (OSError, ValueError):
            self.status.setStringValue_("The latest session could not be restored. Existing work has been kept.")

    @objc.python_method
    def restore_session(self, document):
        self.recovery_saving = True
        try:
            self.restore_session_state(document)
        finally:
            self.recovery_saving = False

    @objc.python_method
    def restore_session_state(self, document):
        authorized = self.context.repo_root
        self.pause()
        self.work_preview = self.held_work_preview = self.displayed_work_preview = None
        self.recovered_draft = None
        self.context = restore_context(document, authorized_project=authorized)
        self.task_setup = document.task_setup.for_live() if document.task_setup else None
        reset_provider_contexts()
        self.practice = document.practice.model_copy(deep=True) if document.practice else None
        if self.practice and self.practice.active:
            if not self.practice.deck.interviewer:
                replacement = next((d for d in load_decks() if d.id == self.practice.deck.id and d.interviewer), None)
                if replacement:
                    self.practice.deck = self.practice.deck.model_copy(update={
                        "interviewer": replacement.interviewer, "prompts": [], "cards": []})
            if self.practice.deck.interviewer and self.practice.deliveries:
                self.practice.interview_pause_seconds += max(0, time.time() - document.saved_at)
        self.practice_log = PracticeLog(self.practice, self.store_practice_record) if self.practice else None
        if self.practice:
            self.practice.session_ids.append(self.context.session_id)
            self.practice_log.record("resumed", {"cursor": self.practice.cursor})
        if self.practice_window:
            self.practice_window.note = self.practice_window.notice = ""
            if self.practice and self.practice.panel:
                restore_placement(self.practice_window.window, self.practice.panel)
        self.context.observation_sink = self.store_observation
        if self.session_archive and not self.demo and self.settings.local_session_memory:
            self.session_archive.record(self.context.session_id, "restored_session", {"saved_at": document.saved_at})
        self.filter_restore_backlog.clear()
        if self.settings.capture_filter_enabled and not self.demo:
            self.filter_restore_backlog.extend(quarantine_legacy_context(self.context))
        for observation in self.context.observations:
            self.store_observation(self.context.session_id, observation)
        self.image_worker.cancel()
        self.visual_output = None
        self.coordinator.context = self.context
        self.context_builder.context = self.context
        self.coordinator.current = document.current
        self.coordinator.restore_context_state()
        self.coordinator.history = list(document.history)
        self.coordinator.pending = None
        self.coordinator.pending_version = None
        self.coordinator.request_id = ""
        self.coordinator.last_requested_revision = -1
        self.coordinator.last_refresh_reason = ""
        # Browsing freezes presentation only; generation/context keep the latest.
        self.coordinator.pinned = False
        self.output_history.clear()
        if document.outputs:
            self.output_history.entries = [item.model_copy(update={"session_id": self.context.session_id}, deep=True)
                                           for item in document.outputs]
        else:
            for response in document.history:
                self.output_history.append(response, session_id=self.context.session_id, goal=self.context.goal,
                                           lane="saved", sources=self.context.observations, at=document.saved_at)
            if document.current:
                self.output_history.append(document.current, session_id=self.context.session_id, goal=self.context.goal,
                                           lane="saved", sources=self.context.observations, at=document.saved_at,
                                           artifacts=document.displayed_artifacts)
        self.visual_output = next((entry for entry in reversed(self.output_history.entries)
                                   if any(a.kind in {"image", "diagram"} for a in entry.response.artifacts)), None)
        self.browser = OutputBrowser(document.output_browser)
        self.say_preview = self.held_say_preview = None
        if document.output_browser:
            for stream in self.browser.state.types.values():
                for version in stream.versions:
                    version.session_id = self.context.session_id
            self.debug_mode = document.debug_mode
        else:
            for entry in self.output_history.entries:
                self.browser.ingest(entry)
            legacy_key = artifact_key(document.selected_id) if document.selected_view == "Artifact" else {
                "Conversation": REPLIES, "Context": CONTEXT, "Observed files": FILES, "History": EVENTS,
            }.get(document.selected_view, "")
            if legacy_key:
                self.browser.select_type(legacy_key, follow=not document.pinned)
                stream = self.browser.current
                if stream and document.selected_output_id:
                    match = next((version for version in stream.versions if version.parent_id == document.selected_output_id), None)
                    if match:
                        stream.cursor = match.id
            self.debug_mode = legacy_key in LIVE_DEBUG or legacy_key == artifact_key("_assistance_plan")
        self.coordinator.artifact_bases = dict(document.artifact_bases)
        self.loaded_base_hashes = dict(document.base_hashes)
        self.restored_artifact_keys = {digest(a.model_dump()) for a in document.displayed_artifacts}
        self.restored_artifact_keys.update(digest(a.model_dump()) for item in document.outputs for a in item.artifacts)
        self.restored_artifact_keys.update(digest(version.artifact.model_dump()) for stream in self.browser.state.types.values()
                                          for version in stream.versions if version.artifact)
        self.goal.setStringValue_(self.context.goal)
        self.refresh_setup_controls()
        self.remember_task_setup()
        self.controls["debug"].setState_(int(self.debug_mode))
        self.body.setSelectedRange_((0, 0))
        view = document.view
        if view:
            from otsc.recovery import load_placement

            placement = (load_placement() if getattr(self.options, "recover_session", False) else None) or view.window
            if placement:
                restore_placement(self.window, placement)
            if self.say_window and view.say_window:
                restore_placement(self.say_window.window, view.say_window)
            self.set_say_window_visible(view.say_window_visible)
            if view.say_draft_text:
                self.held_say_preview = {
                    "identity": "recovered-say", "text": view.say_draft_text,
                    "session_id": self.context.session_id, "task_revision": self.context.task_revision,
                }
                self.browser.state.types[REPLIES].following = False
            self.annotation.setState_(int(view.comments))
            self.composer_open = view.composer_open
            self.controls["task"].setTitle_("Close task" if self.composer_open else "Task…")
            self.goal.setStringValue_(view.goal_draft)
            self.input.setString_(view.context_draft)
            self.source.selectItemAtIndex_(view.speaker_index)
            if view.draft_text and view.draft_category in {GUIDANCE, REPLIES}:
                self.recovered_draft = {"category": view.draft_category, "title": view.draft_title, "text": view.draft_text}
            self.relayout()
        self.render_response()
        if view:
            self.set_click_through(view.click_through)
            AppHelper.callAfter(self.restore_view_scroll, view)
        else:
            self.set_say_window_visible(self.settings.say_window_visible)
        self.trace.record("session_restored", session_id=self.context.session_id, revision=self.context.revision)
        self.status.setStringValue_(
            "Task session restored. Capture is paused; saved proposals need fresh context before reuse."
        )
        self.refresh_practice("Saved practice restored, paused. The current question has not been sent again.")
        if self.practice and self.practice.active:
            self.practice_(None)

    def toggleSessionMemory_(self, sender):
        self.settings.local_session_memory = not self.settings.local_session_memory
        self.configure_session_storage()
        self.memory_menu_item.setState_(int(self.settings.local_session_memory))
        if not self.demo:
            save_settings(self.settings)
        self.checkpoint_if_enabled(force=True)
        self.status.setStringValue_(
            "Task text and proposals will be saved locally. Raw audio and images are excluded."
            if self.settings.local_session_memory
            else "Automatic session saving is off."
        )

    def toggleInspection_(self, sender):
        enabled = not self.effective_settings().inspection_enabled
        if self.task_setup:
            self.task_setup.inspection_enabled = enabled
        else:
            self.settings.inspection_enabled = enabled
        self.inspection_menu_item.setState_(int(enabled))
        self.remember_task_setup()
        self.refresh_setup_controls()
        if not self.demo:
            save_settings(self.settings)
        self.status.setStringValue_(
            "Bounded context inspection enabled for deep responses."
            if enabled
            else "Standard deep response path selected."
        )

    def deleteSessions_(self, sender):
        alert = A.NSAlert.alloc().init()
        alert.setMessageText_("Delete saved task sessions?")
        alert.setInformativeText_(
            "This removes locally saved task text and proposals. The current open task stays in memory."
        )
        alert.addButtonWithTitle_("Cancel")
        alert.addButtonWithTitle_("Delete saved sessions")
        if alert.runModal() != A.NSAlertSecondButtonReturn:
            return
        from otsc.privacy import app_directory
        from otsc.recovery import RecoveryWriter, send_heartbeat

        if self.session_archive:
            self.session_archive.close()
            self.session_archive = None
        if self.recovery_writer:
            self.recovery_writer.close()
            self.recovery_writer = RecoveryWriter()
        send_heartbeat(getattr(self.options, "recovery_fd", None), b"D")

        directory = app_directory() / "sessions"
        removed = 0
        for pattern in ("task-*.json", "autosave-*.json", "autosave.json", "session-*.jsonl"):
            for path in directory.glob(pattern):
                path.unlink(missing_ok=True)
                removed += 1
        for path in (app_directory() / "recovery").glob("*/*.json"):
            if path.name in {"current.json", "previous.json"}:
                path.unlink(missing_ok=True)
                removed += 1
        self.settings.local_session_memory = False
        self.settings.recover_stalls = False
        self.memory_menu_item.setState_(0)
        if not self.demo:
            save_settings(self.settings)
        self.status.setStringValue_(f"Deleted {removed} saved sessions. Automatic session saving and recovery are off.")

    @objc.python_method
    def checkpoint_if_enabled(self, force=False):
        if self.demo or not self.settings.local_session_memory:
            return
        if self.session_archive and self.session_archive.error:
            message = self.session_archive.error
            if self.notice_text != message:
                self.notice_text = message
                self.relayout()
        if not force and time.monotonic() - self.checkpoint_at < 2:
            return
        # Throttle unchanged-state checks too: hashing the entire browser history
        # every 100 ms can be expensive even when there is nothing to save.
        self.checkpoint_at = time.monotonic()
        current = self.coordinator.current
        practice = getattr(self, "practice", None)
        signature = (
            self.context.session_id,
            self.context.revision,
            digest(current.model_dump()) if current else "",
            digest(self.browser.state.model_dump()),
            self.debug_mode,
            self.selected_id,
            (practice.run_id, practice.cursor, practice.active, len(practice.deliveries),
             practice.panel.model_dump_json() if practice.panel else "") if practice else None,
        )
        if not force and signature == self.checkpoint_signature:
            return
        try:
            if self.session_archive and self.session_archive.checkpoint(self.context.session_id, self.make_checkpoint()):
                self.checkpoint_signature = signature
        except (ValueError, OSError):
            self.trace.record("checkpoint_error", error_type="StorageError")
            self.notice_text = "The session checkpoint could not be saved. Check available disk space."
            self.relayout()
        self.checkpoint_at = time.monotonic()

    def markUseful_(self, sender):
        self.record_feedback("useful")

    def markNeedsWork_(self, sender):
        self.record_feedback("needs_work")

    @objc.python_method
    def record_feedback(self, rating):
        artifact = self.current_artifact()
        current = self.displayed_response()
        if not current:
            return
        self.trace.record(
            "feedback",
            session_id=self.context.session_id,
            artifact_hash=digest(artifact.model_dump() if artifact else current.model_dump()),
            rating=rating,
        )
        self.status.setStringValue_("Feedback saved locally: " + rating.replace("_", " ") + ".")

    def showDiagnostics_(self, sender):
        report = self.trace.summary()
        alert = A.NSAlert.alloc().init()
        alert.setMessageText_("Local operational diagnostics")
        alert.setInformativeText_(
            f"{report['generations']} generations · {report['failed']} failures\n"
            f"P50: {report['p50_ms']} ms · P95: {report['p95_ms']} ms\n"
            f"Reported tokens: {report['reported_input_tokens']} input / {report['reported_output_tokens']} output\n"
            "Only operational metadata is logged. Captured content and credentials are excluded."
        )
        alert.runModal()

    def exportArtifact_(self, sender):
        if self.current_work_preview() or self.recovered_draft:
            self.status.setStringValue_("Use Copy draft for completed draft content; file export waits for the completed response.")
            return
        artifact = self.current_artifact()
        if not self.browser.visible:
            return
        panel = A.NSSavePanel.savePanel()
        suffix = {"diagram": ".svg", "image": ".png", "patch": ".diff", "structured": ".json"}.get(artifact.kind if artifact else "text", ".txt")
        filename = Path(artifact.id).name + suffix if artifact else "output.txt"
        panel.setNameFieldStringValue_(filename)
        if panel.runModal() == A.NSModalResponseOK:
            try:
                target = Path(str(panel.URL().path()))
                if artifact and artifact.kind == "image":
                    target.write_bytes(image_path(json.loads(artifact.content)).read_bytes())
                elif artifact and artifact.kind == "patch":
                    target.write_text(artifact.content)
                else:
                    target.write_text(diagram_svg(artifact) if artifact and artifact.kind == "diagram" else self.copy_text())
                self.status.setStringValue_("Artifact exported.")
            except (OSError, ValueError) as error:
                self.status.setStringValue_(str(error))
                self.notice_text = str(error)[:350]
                self.relayout()

    def toggleClickThrough_(self, sender):
        ignore = not self.window.ignoresMouseEvents()
        self.set_click_through(ignore)
        self.status.setStringValue_(
            "Click-through on: transparent backgrounds, opaque text. Press . (MIDI 63), Cmd-Shift-I, or the Dock icon to restore interaction."
            if ignore
            else "Window interaction restored."
        )

    def toggleInvertColors_(self, sender):
        self.set_main_inverted(not self.main_inverted)
        self.status.setStringValue_(
            "Main window colors inverted (white text for dark backgrounds)."
            if self.main_inverted
            else "Main window colors restored to normal."
        )

    def toggleInvertSayColors_(self, sender):
        if not self.say_window:
            return
        self.say_window.set_inverted(not self.say_window.inverted)
        self.status.setStringValue_(
            "Say window colors inverted (white text for dark backgrounds)."
            if self.say_window.inverted
            else "Say window colors set to light (black text for light backgrounds)."
        )

    @objc.python_method
    def set_main_inverted(self, enabled):
        self.main_inverted = bool(enabled)
        self.apply_main_theme()

    @objc.python_method
    def apply_main_theme(self):
        inverted = bool(getattr(self, "main_inverted", False))
        overlay = bool(self.window.ignoresMouseEvents())
        self.root.inverted = inverted
        self.root.background_hex = "000000" if inverted else "f8f4ec"
        self.window.setAppearance_(
            A.NSAppearance.appearanceNamed_(A.NSAppearanceNameDarkAqua if inverted else A.NSAppearanceNameAqua)
        )
        fg = color("ffffff" if inverted else "30291f")
        bg = color("000000" if inverted else "fffdf9")
        win_bg = color("000000" if inverted else "f8f4ec")
        if overlay:
            self.root.background_alpha = 0.0 if inverted else 0.05
        else:
            self.window.setBackgroundColor_(win_bg)
            self.root.background_alpha = 1.0
            for scroll, text in ((self.body_scroll, self.body), (self.code_scroll, self.code_text), (self.input_scroll, self.input)):
                scroll.setBackgroundColor_(bg)
                text.setBackgroundColor_(bg)
        for text in (self.body, self.input):
            text.setTextColor_(fg)
            text.setInsertionPointColor_(fg)
        self.goal.setTextColor_(fg)
        for view in (self.output_title, self.code_info, self.types_label, self.version_label,
                     self.activity, self.status, self.setup_status):
            view.setTextColor_(fg)
        self.notice_label.setTextColor_(color("ff7b72" if inverted else "a12d29"))
        if getattr(self.code_text, "code_document", None):
            self.code_text.set_document(
                self.code_text.code_document,
                getattr(self.code_text, "source_language", ""),
                getattr(self.code_text, "source_path", ""),
            )
        for control in self.type_buttons.values():
            control.setNeedsDisplay_(True)
        for view in (self.root, self.code_text, self.code_scroll.verticalRulerView(), self.body):
            view.setNeedsDisplay_(True)

    @objc.python_method
    def set_click_through(self, enabled):
        set_overlay_appearance(
            self.window, self.root, enabled,
            panes=[(self.body_scroll, self.body), (self.code_scroll, self.code_text), (self.types_scroll, None),
                   (self.input_scroll, self.input), (self.graph_scroll, None), (self.image_scroll, None)],
            fields=[self.goal],
            buttons=[*self.controls.values(), self.add_button, self.source,
                     self.annotation, self.pin, self.older, self.newer, self.latest, self.copy, self.copy_notes, self.export],
            canvases=[self.graph, self.image_canvas, self.types_canvas, self.code_text, self.code_scroll.verticalRulerView()],
            root_alpha=0.0 if self.main_inverted else 0.05,
        )
        self.apply_main_theme()
        if self.say_window:
            self.say_window.set_click_through(enabled)
        self.relayout()
        self.update_navigation_controls()

    def toggleVisibility_(self, sender):
        self.overlay_hidden = not self.overlay_hidden
        if self.overlay_hidden:
            self.practice_was_visible = bool(self.practice_window and self.practice_window.window.isVisible())
            if self.practice_was_visible:
                self.practice_window.window.orderOut_(None)
            if self.capture_selector and self.capture_selector.window.isVisible():
                self.capture_selector.hide()
            self.window.orderOut_(None)
            if self.say_window:
                self.say_window.window.orderOut_(None)
        else:
            self.window.deminiaturize_(None)
            self.window.orderFrontRegardless()
            if self.say_window and self.settings.say_window_visible:
                self.say_window.window.orderFrontRegardless()
            if self.practice_window and getattr(self, "practice_was_visible", False):
                self.practice_window.window.orderFrontRegardless()

    @objc.python_method
    def midi_action(self, action):
        practice = getattr(self, "practice", None)
        if action == "view_context" and practice and practice.active:
            self.practiceNext_(None)
            return
        handlers = {
            "help": self.helpNow_,
            "capture": self.captureNow_,
            "capture_window": self.captureWindow_,
            "new_task": self.newTask_,
            "visibility": self.toggleVisibility_,
            "older_output": self.olderOutput_,
            "newer_output": self.newerOutput_,
            "latest_output": self.latestOutput_,
            "follow": self.toggleRunning_,
            "pin": self.togglePin_,
            "copy_clean": self.copyClean_,
            "click_through": self.toggleClickThrough_,
            "invert_colors": self.toggleInvertColors_,
            "invert_say_colors": self.toggleInvertSayColors_,
        }
        selector = getattr(self, "capture_selector", None)
        capture_visible = bool(selector and selector.window.isVisible())
        target = selector.window if capture_visible else self.window
        if action in handlers:
            handlers[action](None)
        elif action in {"view_artifact", "view_conversation"}:
            self.set_debug(False)
            key = self.browser.actionable(artifacts=True) if action == "view_artifact" else REPLIES if REPLIES in self.browser.state.types else GUIDANCE
            if key and self.browser.select_type(key):
                self.show_selected_output()
        elif action in {"left", "right", "up", "down"}:
            rect = target.frame()
            dx, dy = {"left": (-50, 0), "right": (50, 0), "up": (0, 50), "down": (0, -50)}[action]
            target.setFrameOrigin_((rect.origin.x + dx, rect.origin.y + dy))
        elif action == "center":
            target.center()
        elif action in {"smaller", "bigger"}:
            rect = target.frame()
            step = 50 if action == "bigger" else -50
            minimum = target.minSize()
            target.setFrame_display_(
                (
                    rect.origin,
                    (max(minimum.width, rect.size.width + step), max(minimum.height, rect.size.height + step)),
                ),
                True,
            )
        elif action == "next_view":
            self.cycle_artifact(1)
        elif action == "next_page":
            self.advance_page()
        elif action in {"page_up", "page_down"}:
            self.page_output(-1 if action == "page_up" else 1)
        elif action in {"previous_artifact", "next_artifact"}:
            self.cycle_artifact(-1 if action == "previous_artifact" else 1)
        elif action in {"voice_question", "voice_followup"}:
            self.voice_question()
        if capture_visible and action in {"left", "right", "up", "down", "center", "smaller", "bigger"}:
            selector.changed()

    @objc.python_method
    def cycle_artifact(self, step):
        if self.browser.cycle_type(step, debug=self.debug_mode):
            self.show_selected_output()

    @objc.python_method
    def page_output(self, direction):
        self.hold_output_for_reading()
        scroll = self.output_scroll()
        clip = scroll.contentView()
        bounds = clip.bounds()
        limit = max(0, scroll.documentView().bounds().size.height - bounds.size.height)
        # Keep half of the previous view as context when reading across a boundary.
        y = max(0, min(limit, bounds.origin.y + direction * bounds.size.height / 2))
        clip.scrollToPoint_((bounds.origin.x, y))
        scroll.reflectScrolledClipView_(clip)
        self.show_frozen_status()

    @objc.python_method
    def hold_output_for_reading(self):
        if self.browser.active_key == REPLIES:
            self.hold_say_selection(force=True)
        self.hold_selected_work_preview(force=True)
        self.browser.freeze()
        self.show_frozen_status()

    @objc.python_method
    def advance_page(self):
        self.page_output(1)

    @objc.python_method
    def output_scroll(self):
        if not self.code_scroll.isHidden():
            return self.code_scroll
        if not self.image_scroll.isHidden():
            return self.image_scroll
        return self.graph_scroll if not self.graph_scroll.isHidden() else self.body_scroll

    @objc.python_method
    def output_text(self):
        return self.code_text if not self.code_scroll.isHidden() else self.body

    @objc.python_method
    def voice_question(self):
        if self.demo:
            self.status.setStringValue_("Voice capture is disabled in the synthetic demo.")
            return
        if self.manual_help_pending:
            return
        if self.voice_recording:
            self.voice_recording = False
            self.stop_voice_after_help = self.voice_started_audio
            self.voice_started_audio = False
            self.helpNow_(None)
            return
        if not self.settings.configured:
            self.settings_(None)
            return
        if not (self.settings.microphone or self.settings.system_audio):
            self.status.setStringValue_("Enable a microphone or system-audio input in Settings for voice capture.")
            return
        try:
            needs_audio = self.audio is None or self.audio.stop_event.is_set()
            self.voice_started_audio = needs_audio and not self.running
            if needs_audio:
                self.audio = AudioCapture(self.settings, self.events, self.credentials)
                self.audio.start()
            self.voice_recording = True
            self.status.setStringValue_("Listening. Press 0 (MIDI 62) again to finish the question and ask for help.")
        except Exception as error:
            self.voice_recording = False
            self.status.setStringValue_(redact(str(error)))

    def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
        self.overlay_hidden = False
        self.set_click_through(False)
        if self.say_window and self.settings.say_window_visible:
            self.say_window.window.deminiaturize_(None)
            self.say_window.window.orderFrontRegardless()
        self.window.makeKeyAndOrderFront_(None)
        return True

    def newTask_(self, sender):
        self.recovered_draft = None
        self.say_preview = self.held_say_preview = None
        self.checkpoint_if_enabled(force=True)
        self.pause()
        self.practice = self.practice_log = self.practice_pending = None
        if self.practice_window:
            self.practice_window.note = self.practice_window.notice = ""
        self.refresh_practice()
        self.filter_restore_backlog.clear()
        self.context.goal = ""
        self.context.clear()
        self.task_setup = None
        reset_provider_contexts()
        self.image_worker.cancel()
        self.visual_output = None
        self.goal.setStringValue_("")
        self.input.setString_("")
        self.coordinator.current = self.coordinator.pending = None
        self.coordinator.pending_version = None
        self.coordinator.pinned = False
        self.coordinator.last_requested_revision = -1
        self.coordinator.last_refresh_reason = ""
        self.coordinator.history.clear()
        self.output_history.clear()
        self.displayed_artifacts = []
        self.loaded_base_hashes = {}
        self.restored_artifact_keys = set()
        self.artifact_context = None
        self.body.setSelectedRange_((0, 0))
        self.pin.setTitle_("Pin")
        self.selected_id = ""
        self.browser.clear()
        self.set_say_window_visible(self.settings.say_window_visible)
        self.notice_text = ""
        self.remember_task_setup()
        self.refresh_setup_controls()
        self.update_navigation_controls()
        self.render_response()

    @objc.python_method
    def load_demo(self, design):
        self.checkpoint_if_enabled(force=True)
        self.pause()
        self.practice = self.practice_log = self.practice_pending = None
        self.task_setup = None
        if self.practice_window:
            self.practice_window.note = self.practice_window.notice = ""
        self.refresh_practice()
        self.displayed_artifacts = []
        self.artifact_context = None
        self.body.setSelectedRange_((0, 0))
        self.demo = True
        self.configure_session_storage()
        self.configure_ui_watchdog()
        self.context.set_repo("")
        self.coordinator.current = self.coordinator.pending = None
        self.coordinator.pinned = False
        self.output_history.clear()
        self.browser.clear()
        self.say_preview = self.held_say_preview = None
        self.set_say_window_visible(self.settings.say_window_visible)
        seed_demo(self.context, design=design)
        self.goal.setStringValue_(self.context.goal)
        self.window.setTitle_("Over The Shoulder Coder · Synthetic demo")
        self.coordinator.request(manual=True)

    def demoCode_(self, sender):
        self.load_demo(False)

    def demoDesign_(self, sender):
        self.load_demo(True)

    def windowWillClose_(self, notification):
        self.quit_(None)

    def applicationShouldTerminate_(self, app):
        self.shutdown()
        return A.NSTerminateNow

    @objc.python_method
    def shutdown(self):
        if self.closed:
            return
        from otsc.recovery import send_heartbeat

        send_heartbeat(getattr(self.options, "recovery_fd", None), b"Q")
        self.remember_window()
        self.save_recovery_checkpoint(force=True)
        if self.recovery_writer:
            self.recovery_writer.close()
        self.closed = True
        if getattr(self, "ui_heartbeat_timer", None):
            self.ui_heartbeat_timer.invalidate()
        if getattr(self, "ui_watchdog", None):
            self.ui_watchdog.close()
        self.pause()
        self.checkpoint_if_enabled(force=True)
        self.timer.invalidate()
        self.coordinator.close()
        self.context_builder.close()
        if self.capture_filter:
            self.capture_filter.close()
        self.image_worker.close()
        if self.midi:
            self.midi.close()
        if self.session_archive:
            self.session_archive.record(self.context.session_id, "session_closed", {})
            self.session_archive.close()
        self.screen.close()
        from otsc.codex_server import close_servers

        close_servers()
        if self.capture_selector:
            self.capture_selector.dispose()
            self.capture_selector = None
        if self.say_window:
            self.say_window.dispose()
        if self.practice_window:
            self.practice_window.dispose()
        if not self.demo:
            self.settings.goal = self.context.goal
            rect = self.window.frame()
            self.settings.window_bounds = tuple(int(n) for n in (*rect.origin, *self.root.bounds().size))
            save_settings(self.settings)

    def quit_(self, sender):
        if self.closed:
            return
        self.shutdown()
        A.NSApp.terminate_(None)

    @objc.python_method
    def save_view_image(self, path):
        bitmap = self.root.bitmapImageRepForCachingDisplayInRect_(self.root.bounds())
        self.root.cacheDisplayInRect_toBitmapImageRep_(self.root.bounds(), bitmap)
        data = bitmap.representationUsingType_properties_(A.NSBitmapImageFileTypePNG, {})
        private_write(path, bytes(data))

    @objc.python_method
    def smoke_tick(self):
        from otsc.native_smoke import smoke_tick

        smoke_tick(self)


def run(options):
    app = A.NSApplication.sharedApplication()
    app.setActivationPolicy_(A.NSApplicationActivationPolicyRegular)
    controller = Controller.alloc().initWithOptions_(options)
    app.setDelegate_(controller)
    AppHelper.runEventLoop()
