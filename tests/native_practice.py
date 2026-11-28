"""Exercise practice controls and rendering with synthetic providers and speech."""

# ruff: noqa: E402
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(sys.argv[1]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
os.environ["OTSC_DATA_DIR"] = str(ROOT / "private-data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import AppKit as A
import objc
from Foundation import NSDate, NSRunLoop

from otsc.app import Controller
from otsc.interviewer import InterviewBrief
from otsc.models import Artifact, Assistance, ConversationResponse, NoAnswerUpdate
from otsc.output_categories import SAY, WORK
from otsc.parallel_assistance import CategoryCoordinator
from otsc.practice import PracticeDeck, load_decks, practice_directory
from otsc.privacy import private_write
from otsc.sessions import load_session, save_session
from otsc.telemetry import TraceStore

snapshots = []
hold = threading.Event()
hold.set()


class Source:
    def generate(self, snapshot, lane, token, progress):
        snapshots.append((lane, snapshot))
        if lane == "visual":
            return NoAnswerUpdate(reason="No drawing needed")
        text = "Use diff to mark each booking's endpoints, then accumulate the reserved seats."
        code = "def flight_bookings(n, bookings):\n    diff = [0] * n\n    for first, last, seats in bookings:\n        diff[first - 1] += seats\n        if last < n:\n            diff[last] -= seats\n    total = 0\n    for i in range(n):\n        total += diff[i]\n        diff[i] = total\n    return diff\n"
        if lane == "quick":
            progress("Reply draft: " + text)
        else:
            progress("Work draft: " + json.dumps(dict(key="code", title="Flight bookings", presentation="code",
                content=code, language="python", path="", basis="example", source_ids=[], complete=True)))
        while not hold.wait(.01):
            token.check()
        token.check()
        return Assistance(task="Flight bookings", summary="", observed_files=[], open_questions=[],
            conversation=[ConversationResponse(source_id="", action="answer", text=text, artifact_effect="")] if lane == "quick" else [],
            artifacts=[Artifact(id="code", title="Flight bookings", kind="code", content=code, language="python",
                                path="", basis="example", source_ids=[], annotations=[], nodes=[], edges=[])] if lane == "deep" else [])


class Audio:
    id = "synthetic-audio"

    def __init__(self):
        self.stop_event = threading.Event()

    def flush_for_help(self, **kwargs):
        return "boundary"

    def stop(self):
        self.stop_event.set()


with objc.autorelease_pool():
    A.NSApplication.sharedApplication()
    ui = Controller.alloc().initWithOptions_(SimpleNamespace(demo=True, design_demo=False, smoke_test=str(ROOT), disable_midi=True))
    ui.timer.invalidate()
    ui.options.smoke_test = None
    ui.coordinator.close()
    ui.context_builder.close()
    ui.trace = TraceStore(directory=ROOT / "traces", source="synthetic-practice")
    ui.coordinator = CategoryCoordinator(ui.context, lambda lane: Source(), trace=ui.trace)
    checks = []

    def pump():
        for events in (ui.events, ui.coordinator.events):
            while True:
                try:
                    ui.handle_event(events.get_nowait())
                except queue.Empty:
                    break
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.003))
        ui.relayout()
        ui.root.displayIfNeeded()
        if ui.practice_log:
            ui.record_practice_visible()

    def until(condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            pump()
            if condition():
                return
            time.sleep(.005)
        raise AssertionError("Native practice check timed out")

    def snapshot(name):
        root = ui.practice_window.root
        root.displayIfNeeded()
        bitmap = root.bitmapImageRepForCachingDisplayInRect_(root.bounds())
        root.cacheDisplayInRect_toBitmapImageRep_(root.bounds(), bitmap)
        private_write(ROOT / name, bytes(bitmap.representationUsingType_properties_(A.NSBitmapImageFileTypePNG, {})))

    try:
        ui.start_practice(load_decks()[0])
        ui.practice_(None)
        ui.browser.select_type(WORK, follow=True)
        ui.window.orderFrontRegardless()
        ui.set_say_window_visible(True)
        ui.settings.local_session_memory = False
        assert ui.practice.cursor == 0 and not ui.running and not snapshots
        assert not ui.practice_answers_ready()
        checks.append("Opening practice is paused and sends no questions or model requests")
        snapshot("practice-ready.png")

        ui.midi_action("view_context")
        ui.midi_action("view_context")
        until(lambda: len(ui.output_history.entries) == 2)
        assert ui.practice.cursor == 1
        assert all(s.observations[-1].speaker == "other_people" for _, s in snapshots)
        for _, context in snapshots:
            for prompt in ui.practice.deck.prompts[1:]:
                assert prompt.text not in str(context)
        assert any(r["event"] == "first_visible" for r in ui.practice_log.rows())
        checks.append("M3 sends exactly one prompt; both output workers receive no future questions")
        ui.capture_practice_view("issue", explicit=True)
        assert any(r["event"] == "view" for r in ui.practice_log.rows()), ui.practice_log.rows()[-1]
        assert not any(r["event"] == "view_error" for r in ui.practice_log.rows())
        snapshot("practice-question.png")
        ui.practice_window.window.setContentSize_((620, 458))
        ui.practice_window.relayout()
        snapshot("practice-minimum.png")
        checks.append("Native panel and private visible-pane snapshots render at normal and minimum sizes")

        # Exercise the real manual-help boundary without recording or calling APIs.
        ui.demo = False
        ui.settings.configured = True
        ui.settings.transcription = "local"
        ui.settings.capture_filter_enabled = False
        ui.capture_context = Mock()
        ui.audio = Audio()
        ui.capture_busy = True  # A slow fresh screenshot must not gate a typed question.
        ui.practice_last_click = -1
        before = len(snapshots)
        ui.midi_action("view_context")
        assert ui.practice.cursor == 1 and ui.practice_pending
        ui.handle_event(dict(type="speech", capture_id=ui.audio.id, channel="microphone", speaker="primary_user",
                             text="I have explained the approach and will implement it.", at=time.time()))
        ui.handle_event(dict(type="audio_flushed", capture_id=ui.audio.id, flush_id="boundary", complete=True))
        until(lambda: len(snapshots) >= before + 3)
        assert ui.practice.cursor == 2 and not ui.practice_pending
        assert ui.context.observations[-2].speaker == "primary_user"
        assert ui.context.observations[-1].text == ui.practice.current.text
        ui.capture_busy = False
        checks.append("Earlier speech precedes Next; new OCR does not delay delivery")

        before = len(snapshots)
        ui.practice_window.repeat_(None)
        assert len(snapshots) == before and ui.practice.cursor == 2
        ui.practice_last_click = -1
        ui.send_practice_card("scope")
        ui.handle_event(dict(type="audio_error", capture_id=ui.audio.id, message="Synthetic transcription failure"))
        until(lambda: len(snapshots) >= before + 3)
        assert ui.practice.cursor == 2 and ui.practice.sent_card("scope")
        before = len(snapshots)
        ui.send_practice_card("scope")
        assert len(snapshots) == before
        checks.append("Facts keep the question cursor; repeated facts only display; audio failure proceeds")

        ui.practice_last_click = -1
        ui.practiceNext_(None)
        assert ui.practice_pending
        ui.pause()
        assert not ui.practice_pending and ui.practice.cursor == 2
        ui.demo = True
        ui.context.add("screen", "def flight_bookings(n, bookings):\n    pass", "screen")
        hold.clear()
        ui.practice_last_click = -1
        ui.practiceNext_(None)
        until(lambda: ui.work_preview and ui.work_preview["status"] == "streaming")
        old_job = ui.work_preview["job"]
        ui.browser.freeze()
        ui.hold_selected_work_preview()
        ui.practice_last_click = -1
        ui.practiceNext_(None)
        assert old_job.token.event.is_set()
        assert ui.practice.cursor == 4 and not ui.browser.frozen
        assert ui.held_work_preview is None and ui.browser.state.types[SAY].following
        hold.set()
        until(lambda: any(r["event"] == "model_result" and r["question_id"] == "q04" and r["data"]["outcome"] == "result" for r in ui.practice_log.rows()))
        assert any(r["event"] == "partial_output" for r in ui.practice_log.rows())
        checks.append("Pause cancels pending Next; advancing cancels older inference, retains drafts and resumes Say/Work")

        path = save_session(ui.make_checkpoint(), ROOT / "checkpoint.json")
        cursor, count, old_session = ui.practice.cursor, len(ui.context.observations), ui.context.session_id
        ui.restore_session(load_session(path))
        assert ui.practice.cursor == cursor and len(ui.context.observations) == count
        assert not ui.running and not ui.audio and not ui.practice_pending
        assert old_session in ui.practice.session_ids and ui.context.session_id in ui.practice.session_ids
        checks.append("Restore preserves question, facts and panel placement; starts paused without repeating inputs")

        ui.practice_window.window.close()
        assert not ui.closed and ui.practice.active
        ui.practice_(None)
        before = len(snapshots)
        ui.practice_last_click = -1
        ui.practiceFinish_(None)
        until(lambda: (practice_directory(ui.practice) / "review.html").exists())
        assert not ui.practice.active and not ui.running and len(snapshots) == before
        ui.midi_action("view_context")
        assert not ui.debug_mode and not ui.practice.active
        checks.append("Closing panel does not close OTSC; Finish exports without another answer; M3 is inactive outside Practice")

        ui.practice_window.selector.selectItemAtIndex_(1)
        ui.practice_window.refresh()
        assert ui.practice_window.selector.indexOfSelectedItem() == 1
        ui.practice_window.start_(None)
        assert ui.practice.deck.id == "review_drill" and ui.practice.cursor == 0
        ui.newTask_(None)
        assert ui.practice is None
        checks.append("A new deck or ordinary task clears practice controls without corrupting the old checkpoint")

        ui.demo = False
        ui.settings.configured = True
        ui.capture_context = Mock()
        brief = InterviewBrief(situation="Support queue", facts=["Private reference for the practice partner only"])
        adaptive = PracticeDeck(id="customer", title="Customer walkthrough", language="", interviewer=brief)
        ui.start_practice(adaptive)
        ui.practice_window.refresh()
        assert ui.runtime_settings().deep.service_tier == "default"
        ui.practice_window.standard_speed.performClick_(None)
        assert ui.runtime_settings().deep.service_tier == "priority"
        ui.practice_window.standard_speed.performClick_(None)
        assert ui.runtime_settings().deep.service_tier == "default"
        interviewer = Mock()
        interviewer.generate_json.side_effect = [{"utterance":"What would you explore first?"},
                                                 {"utterance":"Handling time matters most to us."}]
        with patch("otsc.app.provider_for", return_value=interviewer) as factory:
            ui.midi_action("view_context")
            until(lambda: ui.practice.cursor == 1)
            assert factory.call_args.args[0].service_tier == "default"
            ui.practice_last_click = -1
            ui.practiceNext_(None)
            assert not ui.practice_pending and interviewer.generate_json.call_count == 1
            ui.source.selectItemWithTitle_("You")
            ui.input.setString_("Which outcome matters most to your team?")
            ui.addContext_(None)
            ui.practice_last_click = -1
            ui.practiceNext_(None)
            until(lambda: ui.practice.cursor == 2)
            dialogue = json.loads(interviewer.generate_json.call_args.kwargs["prompt"])["dialogue"]
            assert dialogue[-1] == {"speaker":"candidate", "text":"Which outcome matters most to your team?"}
            assert ui.practice.current.text == "Handling time matters most to us."
            assert brief.facts[0] not in str(ui.context.snapshot().prompt_context())
            snapshot("adaptive-practice.png")
            ui.restore_session(ui.make_checkpoint())
            assert ui.practice.current.text == "Handling time matters most to us." and not ui.running
            assert ui.practice.interviewer_dialogue()[:2] == dialogue
            ui.practice_last_click = -1
            ui.practiceFinish_(None)
            assert not ui.practice.active and ui.runtime_settings().deep.service_tier == "priority"
        checks.append("Adaptive M3 uses only delivered speech, restores the interview, and confines Standard speed to mock requests")

        report = {"passed": True, "checks": checks, "live_model_calls": 0, "audio_or_screen_captures": 0}
        private_write(ROOT / "report.json", json.dumps(report, indent=2))
        print(json.dumps(report, indent=2), flush=True)
    finally:
        hold.set()
        ui.demo = True
        ui.shutdown()
        ui.window.orderOut_(None)
