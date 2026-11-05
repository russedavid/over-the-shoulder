"""Stress native delivery/history with concurrent, deliberately faulty workers.

Synthetic text only. No captures, playback, real MIDI ports or external models.
"""

import argparse
import json
import os
import queue
import resource
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import AppKit as A
import objc
import Quartz as Q
from Foundation import NSDate, NSRunLoop

from otsc.app import Controller
from otsc.models import NoAnswerUpdate
from otsc.output_categories import SAY, WORK
from otsc.parallel_assistance import CategoryCoordinator, WorkProvider
from otsc.planning import CombinedTaskProvider
from otsc.privacy import private_directory, private_write
from otsc.provider_status import ResponseIncomplete
from otsc.quick import QuickProvider
from otsc.settings import ModelChoice


class ScriptedProvider:
    choice = ModelChoice()

    def __init__(self):
        self.last_raw_text = ""

    def generate_json(self, snapshot, lane, token, progress, **kwargs):
        event = json.loads(snapshot.observations[-1].text)
        number, mode = event["turn"], event["mode"]
        if mode == "before_content":
            raise RuntimeError("Synthetic service failure before content")
        if mode == "unchanged":
            return {"answer_needed": False, "reason": "The existing answer still applies."} if lane == "quick" else {
                "decision": {"answer_needed": False, "answer_reason": "The existing answer still applies."}}
        reply = f"Turn {number}: retain the queue bound and report dropped events."
        lines = 500 if number % 9 == 0 else 6
        code = "\n".join(f"event_count_{index} = {number + index}" for index in range(lines)) + "\n"
        if mode == "unicode":
            reply += " \ud800"
            code += "# Corrupted character: \ud800\n"
        if lane == "quick":
            raw = {"response": {"conversation": [{"text": reply, "source_id": None}]}, "answer_needed": True}
        else:
            raw = {"decision": {"plan": None}, "outputs": [{"key": "implementation", "source_ids": None,
                   "code": {"content": code, "language": "python", "basis": "example", "annotations": []}}]}
            if mode == "wrong_shape":
                raw = {"artifacts": {"implementation": {"content": code, "kind": "code", "language": "python"}}}
        wire = json.dumps(raw)
        cutoff = len(wire)//2 if mode in {"disconnect", "slow"} else len(wire)
        for stop in range(20, cutoff + 20, 20 if lane == "quick" else 100):
            token.check()
            self.last_raw_text = wire[:min(stop, cutoff)]
            progress.preview_parser(self.last_raw_text)
            token.event.wait(.001)
        self.last_raw_text = wire[:cutoff]
        progress.preview_parser(self.last_raw_text)
        if mode == "slow":
            token.event.wait(.2)
            token.check()
        if mode == "disconnect":
            raise ResponseIncomplete("Synthetic connection interruption")
        if mode == "parse_error":
            raise ValueError("Synthetic malformed envelope")
        return raw


class NoVisual:
    def generate(self, *args):
        return NoAnswerUpdate(reason="No image needed in the synthetic session.")


def run(directory, turns, simulated_minutes=120):
    directory = private_directory(Path(directory))
    os.environ["OTSC_DATA_DIR"] = str(directory / "app-data")
    A.NSApplication.sharedApplication()
    controller = Controller.alloc().initWithOptions_(SimpleNamespace(demo=True, design_demo=False,
                                smoke_test=str(directory), disable_midi=True))
    controller.timer.invalidate()
    controller.options.smoke_test = None
    controller.window.setTitle_("OTSC synthetic failure session")
    controller.coordinator.close()
    clock = [controller.context.clock()]
    controller.context.clock = lambda: clock[0]
    providers = {"quick": QuickProvider(ScriptedProvider(), verbal_only=True),
                 "deep": WorkProvider(CombinedTaskProvider(ScriptedProvider())), "visual": NoVisual()}
    controller.coordinator = CategoryCoordinator(controller.context, providers.get, trace=controller.trace)
    controller.browser.select_type(SAY, follow=True)
    controller.set_say_window_visible(True)
    controller.show_selected_output()
    rows, failures, durations, memory_samples = [], [], [], []
    modes = ("normal", "disconnect", "normal", "before_content", "wrong_shape", "parse_error", "unicode", "unchanged")
    started = time.monotonic()

    def pump():
        before = time.perf_counter()
        for _ in range(500):
            try:
                event = controller.coordinator.events.get_nowait()
            except queue.Empty:
                break
            controller.handle_event(event)
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.002))
        durations.append(time.perf_counter()-before)

    def submit(number, mode):
        controller.context.add("speech", json.dumps({"turn": number, "mode": mode}), "system", "other_people")
        controller.coordinator.request(manual=True)

    try:
        for number in range(turns):
            clock[0] += simulated_minutes * 60 / turns
            mode = modes[number % len(modes)]
            before = time.monotonic()
            # AppKit's normal event loop drains temporary native allocations.
            # This manually driven session must do the same for meaningful RSS.
            pool = objc.autorelease_pool()
            pool.__enter__()
            try:
                controller.midi_action("latest_output")
                controller.browser.select_type(SAY if number % 2 == 0 else WORK, follow=True)
                controller.show_selected_output()
                held = number > 2 and number % 5 == 0
                if held:
                    controller.togglePin_(None)
                prior = controller.copy_text()
                if number % 11 == 0:
                    # Supersede an in-flight request, then let its cancellation race
                    # with the new worker's events in the actual controller queue.
                    submit(-number-1, "slow")
                    for _ in range(4):
                        pump()
                    controller.preserve_interrupted_output()
                submit(number, mode)
                deadline = time.monotonic() + 8
                while controller.coordinator.active_lanes and time.monotonic() < deadline:
                    pump()
                pump()
                assert not controller.coordinator.active_lanes, "Workers did not settle"
                if held:
                    assert controller.copy_text() == prior, "A failure or new output replaced held text"
                controller.midi_action("latest_output")
                controller.show_selected_output()
                current = controller.copy_text()
                if mode == "before_content":
                    assert current, "The previous output disappeared"
                elif mode != "unchanged":
                    expected = f"Turn {number}:" if controller.browser.active_key == SAY else f"event_count_0 = {number}"
                    assert expected in current, ("Newest output missing", mode, current[:100])
                if mode == "disconnect":
                    assert controller.say_presentation()[2], "Interrupted Say text disappeared"
                    assert controller.current_work_preview() is not None or controller.browser.active_key == SAY
                # Exercise real mouse-wheel rendering and the same MIDI routes.
                scroll = controller.output_scroll()
                wheel = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, -160)
                scroll.scrollWheel_(A.NSEvent.eventWithCGEvent_(wheel))
                if number % 6 == 0:
                    controller.window.setContentSize_((820 + (number % 3)*90, 620))
                if number % 7 == 0:
                    controller.olderOutput_(None)
                    controller.newerOutput_(None)
                    controller.midi_action("latest_output")
                controller.make_checkpoint().model_dump_json()
                if number in (turns//2, turns-1):
                    controller.save_view_image(directory / f"turn-{number}.png")
                rows.append(dict(turn=number, mode=mode, passed=True, seconds=time.monotonic()-before))
            except Exception as error:
                failures.append(dict(turn=number, mode=mode, error=type(error).__name__, message=str(error)[:400]))
                controller.coordinator.cancel()
                controller.work_preview = controller.held_work_preview = controller.say_preview = controller.held_say_preview = None
                controller.midi_action("latest_output")
            finally:
                pool.__exit__(None, None, None)
            if number % 10 == 0:
                print(json.dumps({"turn": number, "failures": len(failures)}), flush=True)
            if number % 100 == 0:
                memory_samples.append({"turn": number, "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                                       "history_entries": len(controller.output_history.entries)})
        # Persistence and both windows must survive all preceding failures.
        controller.midi_action("latest_output")
        controller.browser.select_type(WORK, follow=True)
        controller.show_selected_output()
        submit(turns, "disconnect")
        deadline = time.monotonic() + 8
        while controller.coordinator.active_lanes and time.monotonic() < deadline:
            pump()
        pump()
        saved = controller.make_checkpoint()
        prior = controller.copy_text()
        prior_say = controller.say_presentation()[0]
        controller.restore_session(saved)
        assert controller.copy_text() == prior, "Checkpoint restore changed selected output"
        assert controller.say_presentation()[0] == prior_say, "Checkpoint restore lost the interrupted Say draft"
        assert not controller.running and not controller.audio
        assert controller.say_window.window.sharingType() == A.NSWindowSharingNone
        result = dict(passed=not failures, turns=turns, completed_turns=len(rows), failures=failures, results=rows,
                      simulated_minutes=simulated_minutes, memory_samples=memory_samples,
                      elapsed_seconds=time.monotonic()-started, maximum_pump_seconds=max(durations),
                      history_entries=len(controller.output_history.entries),
                      live_model_calls=0, capture_calls=0, audio_playback=False)
        private_write(directory / "result.json", json.dumps(result, indent=2))
    finally:
        controller.shutdown()
    print(json.dumps({key:value for key,value in result.items() if key != "results"}), flush=True)
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--turns", type=int, default=100)
    parser.add_argument("--simulated-minutes", type=int, default=120)
    arguments = parser.parse_args()
    run(arguments.output, arguments.turns, arguments.simulated_minutes)
