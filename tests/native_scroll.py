"""Native scrolling stress check using only owned synthetic content.

Run explicitly on macOS: python tests/native_scroll.py --output /tmp/otsc-scroll
No hardware MIDI port, capture device or model provider is opened.
"""

import argparse
import json
import queue
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import AppKit as A
import Quartz as Q
from Foundation import NSDate, NSRunLoop

from otsc.app import Controller
from otsc.midi import MidiInput
from otsc.models import Artifact, Assistance, ConversationResponse, LineAnnotation
from otsc.native_smoke import publish
from otsc.output_categories import SAY, WORK
from otsc.privacy import private_directory, private_write


def run(output, iterations=120):
    directory = private_directory(Path(output))
    A.NSApplication.sharedApplication()
    options = SimpleNamespace(demo=True, design_demo=False, smoke_test=str(directory), disable_midi=True)
    print("Creating synthetic scroll window", flush=True)
    controller = Controller.alloc().initWithOptions_(options)
    controller.timer.invalidate()
    controller.options.smoke_test = None
    controller.coordinator.cancel()
    source = controller.context.snapshot().observations[0].id
    code = "\n".join(f"measurement_{i} = {i}  # Synthetic Unicode 🧭 λ" for i in range(180)) + "\n"
    artifact = Artifact(id="scroll-fixture", title="Synthetic long code", kind="code", language="python", path="fixture.py",
                        basis="example", source_ids=[source], content=code, nodes=[], edges=[],
                        annotations=[LineAnnotation(line=i+1, explanation="Preserve the value and its source line while this explanation wraps across the viewport. " + str(i))
                                     for i in range(180)])
    response = Assistance(task="Synthetic scroll check", summary="", artifacts=[artifact], conversation=[], observed_files=[], open_questions=[])
    publish(controller, response)
    speech = response.model_copy(update={"artifacts": [], "conversation": [ConversationResponse(
        source_id=source, action="answer", text="\n".join(f"Explanation line {i}." for i in range(160)), artifact_effect="")], "summary": ""}, deep=True)
    publish(controller, speech, "quick")
    controller.browser.select_type(WORK, follow=True)
    controller.show_selected_output()
    midi_events, midi_clock = queue.Queue(), [0.0]
    receiver = MidiInput(midi_events, clock=lambda: midi_clock[0])
    samples = []

    def press(note):
        midi_clock[0] += .2
        receiver.receive(SimpleNamespace(type="note_on", channel=0, note=note, velocity=100))
        controller.handle_event(midi_events.get_nowait())

    try:
        with patch.object(controller.coordinator, "request") as inference, patch.object(controller.screen, "capture") as capture:
            for index in range(iterations):
                if index % 20 == 0:
                    print(f"Scroll action {index}/{iterations}", flush=True)
                started = time.monotonic()
                if index % 20 == 0:
                    press(47 if index % 40 == 0 else 42)
                if index % 15 == 0:
                    press(51 if index % 30 == 0 else 46)
                if index % 12 == 0:
                    press(63)
                scroll = controller.output_scroll()
                if not controller.window.ignoresMouseEvents():
                    event = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, -120 if index % 16 < 8 else 120)
                    scroll.scrollWheel_(A.NSEvent.eventWithCGEvent_(event))
                press(50 if index % 16 < 8 else 48)
                before = controller.copy_text()
                if index % 10 == 0:
                    updated = response.model_copy(deep=True)
                    updated.artifacts[0].content = code.replace("measurement_0 = 0", f"measurement_0 = {index+1}")
                    publish(controller, updated)
                    assert controller.copy_text() == before, "Incoming answers replaced held content"
                if index % 8 == 0:
                    press(60)
                if controller.browser.active_key == WORK:
                    all_rows = controller.code_text.row_rects()
                    visible = controller.code_text.visible_row_rects()
                    assert 0 < len(visible) < len(all_rows)
                    clip = controller.code_scroll.contentView().frame()
                    ruler = controller.code_scroll.verticalRulerView().frame()
                    source_left = clip.origin.x + controller.code_text.textContainerOrigin().x - controller.code_scroll.contentView().bounds().origin.x
                    assert source_left >= ruler.origin.x + ruler.size.width - .1
                NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.002))
                if index in (39, 79, iterations-1):
                    controller.save_view_image(directory / f"scroll-{index}.png")
                samples.append(time.monotonic() - started)
            inference.assert_not_called()
            capture.assert_not_called()
        assert controller.browser.active_key in (SAY, WORK)
        private_write(directory / "result.json", json.dumps({"passed": True, "iterations": iterations,
            "maximum_step_seconds": max(samples), "total_seconds": sum(samples), "live_capture": False, "live_model_calls": False,
            "checks": ["native wheel events", "MIDI 7/9 paging", "category switches", "resize", "click-through",
                       "new answers preserve held code", "Latest resumes", "visible gutter rows stay outside source text"]}, indent=2))
    finally:
        controller.shutdown()
    print((directory / "result.json").read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    arguments = parser.parse_args()
    run(arguments.output)
