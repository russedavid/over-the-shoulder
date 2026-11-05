"""Verify fast/preferred takeover in both native panes with controlled streams."""

# ruff: noqa: E402
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(sys.argv[1]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
os.environ["OTSC_DATA_DIR"] = str(ROOT / "private-data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import AppKit as A
import objc
from Foundation import NSDate, NSRunLoop

from otsc.app import Controller
from otsc.code_rendering import draft_document
from otsc.models import Assistance, NoAnswerUpdate
from otsc.output_categories import SAY, WORK, CategoryBrowser
from otsc.output_history import OutputHistory
from otsc.parallel_assistance import CategoryCoordinator
from otsc.parallel_reasoning import ParallelReasoningProvider
from otsc.settings import ModelChoice

preferred_start = threading.Event()
preferred_finish = threading.Event()


def result(lane, level):
    code = f"{level} = 2\n"
    return Assistance.model_validate(
        dict(
            task="Native takeover",
            summary="",
            observed_files=[],
            open_questions=[],
            conversation=[dict(source_id="", action="answer", text=level + " reply", artifact_effect="")]
            if lane == "quick"
            else [],
            artifacts=[]
            if lane == "quick"
            else [
                dict(
                    id="code",
                    kind="code",
                    title=level + " code",
                    content=code,
                    language="python",
                    path="",
                    basis="example",
                    source_ids=[],
                    annotations=[dict(line=1, explanation=level + " comment")],
                    nodes=[],
                    edges=[],
                ),
                dict(
                    id="example",
                    kind="explanation",
                    title="Example",
                    content=level + " worked example",
                    language="",
                    path="",
                    basis="discussion",
                    source_ids=[],
                    annotations=[],
                    nodes=[],
                    edges=[],
                ),
            ],
        )
    )


class Source:
    choice = ModelChoice(provider="codex", model="synthetic")

    def __init__(self, level):
        self.level = level

    def generate(self, snapshot, lane, token, progress):
        if self.level == "preferred":
            assert preferred_start.wait(10)
            if lane == "quick":
                progress("Reply draft: P")
            else:
                progress(
                    "Work draft: "
                    + json.dumps(
                        dict(
                            key="code",
                            title="Preferred",
                            presentation="code",
                            content="p",
                            language="python",
                            path="",
                            basis="example",
                            source_ids=[],
                            complete=False,
                        )
                    )
                )
            assert preferred_finish.wait(10)
        token.check()
        return result(lane, self.level)


class NoVisual:
    def generate(self, *args):
        return NoAnswerUpdate(reason="No drawing")


with objc.autorelease_pool():
    A.NSApplication.sharedApplication()
    ui = Controller.alloc().initWithOptions_(
        SimpleNamespace(demo=True, design_demo=False, smoke_test=str(ROOT), disable_midi=True)
    )
    ui.timer.invalidate()
    ui.options.smoke_test = None
    ui.coordinator.close()
    ui.context_builder.close()
    ui.context.set_goal("Synthetic native stream takeover test")
    ui.coordinator = CategoryCoordinator(
        ui.context,
        lambda lane: NoVisual() if lane == "visual" else ParallelReasoningProvider(Source("fast"), Source("preferred")),
    )
    ui.browser = CategoryBrowser()
    ui.output_history = OutputHistory()
    ui.browser.visible_keys.add(SAY)
    ui.browser.resume_type(SAY)
    ui.browser.select_type(WORK, follow=True)
    ui.window.setContentSize_((1026, 600))
    ui.window.orderOut_(None)
    ui.say_window.window.orderOut_(None)
    ui.annotation.setState_(True)
    checks = {}

    def pump():
        while True:
            try:
                event = ui.coordinator.events.get_nowait()
            except queue.Empty:
                break
            ui.handle_event(event)
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.005))
        ui.relayout()
        ui.root.displayIfNeeded()
        ui.say_window.root.displayIfNeeded()

    def until(condition):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            pump()
            if condition():
                return
            time.sleep(0.01)
        raise AssertionError("Native condition timed out")

    def capture(name):
        ui.save_view_image(ROOT / (name + "-work.png"))
        root = ui.say_window.root
        bitmap = root.bitmapImageRepForCachingDisplayInRect_(root.bounds())
        root.cacheDisplayInRect_toBitmapImageRep_(root.bounds(), bitmap)
        (ROOT / (name + "-say.png")).write_bytes(
            bytes(bitmap.representationUsingType_properties_(A.NSBitmapImageFileTypePNG, {}))
        )

    try:
        ui.coordinator.request(manual=True)
        until(lambda: ui.work_preview and ui.work_preview["data"].get("completed_response") and ui.say_preview)
        assert ui.say_presentation()[0] == "fast reply"
        document, _ = draft_document(ui.work_preview["job"].snapshot, ui.work_preview["data"], comments=True)
        assert any("fast comment" in row.text for row in document.rows)
        assert any("fast worked example" in row.text for row in document.rows)
        assert len(ui.output_history.entries) == 0
        checks["fast_complete_with_notes_and_example_before_preferred"] = True
        capture("01-fast")
        ui.hold_selected_work_preview(force=True)
        ui.hold_say_selection(force=True)
        preferred_start.set()
        until(lambda: ui.work_preview["data"]["content"] == "p" and ui.say_preview["text"] == "P")
        assert ui.current_work_preview()["data"]["content"] == "fast = 2\n"
        assert ui.say_presentation()[0] == "fast reply"
        checks["held_work_and_say_preserve_fast"] = True
        capture("02-held")
        ui.latestOutput_(None)
        pump()
        assert ui.current_work_preview()["data"]["content"] == "p"
        assert ui.say_presentation()[0] == "P"
        assert "completed_response" not in ui.work_preview["data"]
        assert {"quick", "deep"} <= ui.coordinator.active_lanes
        assert not preferred_finish.is_set()
        checks["first_preferred_character_visible_before_completion"] = True
        capture("03-preferred-first")
        preferred_finish.set()
        until(lambda: not ui.coordinator.active_lanes)
        assert ui.say_presentation()[0] == "preferred reply"
        assert ui.browser.state.types[WORK].visible.response.artifacts[0].content == "preferred = 2\n"
        assert len(ui.browser.state.types[WORK].versions) == 1 and len(ui.browser.state.types[SAY].versions) == 1
        assert len(ui.output_history.entries) == 2
        checks["only_final_preferred_published_per_category"] = True
        capture("04-preferred-complete")
        (ROOT / "checks.json").write_text(json.dumps(checks, indent=2) + "\n")
        print(json.dumps(checks, indent=2))
    finally:
        preferred_start.set()
        preferred_finish.set()
        ui.shutdown()
