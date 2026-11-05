"""Native correction and reading-position checks; synthetic input, no capture/model calls."""

# ruff: noqa: E402 — isolate persistence before importing the application.
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

DIRECTORY = Path(sys.argv[1]).resolve()
DIRECTORY.mkdir(parents=True, exist_ok=True)
os.environ["OTSC_DATA_DIR"] = str(DIRECTORY / "private-data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import AppKit as A
import objc
import Quartz as Q
from Foundation import NSDate, NSRunLoop

from otsc.app import Controller
from otsc.code_rendering import code_document
from otsc.delivery import prepare_response
from otsc.models import ScreenReading
from otsc.native_smoke import publish
from otsc.output_categories import WORK
from otsc.scheduler import Cancellation, Job


def run():
    A.NSApplication.sharedApplication()
    c = Controller.alloc().initWithOptions_(
        SimpleNamespace(demo=True, design_demo=False, smoke_test=str(DIRECTORY), disable_midi=True)
    )
    c.timer.invalidate()
    c.options.smoke_test = None
    c.coordinator.cancel()
    c.window.setContentSize_((1026, 600))
    c.annotation.setState_(False)
    checks = {}
    try:
        before = "\n".join(f"value_{i} = {i}" for i in range(1, 81))
        numbered = "\n".join(f"{i} | {line}" for i, line in enumerate(before.splitlines(), 1))
        text = "Editor: values.py\n" + numbered
        reading = ScreenReading(
            visible_text=text,
            facts=[],
            inferred_task="",
            uncertainties=[],
            important_details=[],
            code_blocks=[dict(path="values.py", raw_text=numbered, gutter_separator=" | ")],
        )
        observed = c.context.add("screen", text, "screen", reading=reading.model_dump())
        snapshot = c.context.snapshot()

        def response(after, title):
            return prepare_response(
                dict(
                    task="Edit values",
                    summary="",
                    conversation=[],
                    observed_files=[],
                    open_questions=[],
                    artifacts=[
                        dict(
                            id="values",
                            title=title,
                            kind="code",
                            language="python",
                            path="values.py",
                            basis="observed_fragment",
                            content=after,
                            source_ids=[observed.id],
                            annotations=[],
                            nodes=[],
                            edges=[],
                        ),
                        dict(
                            id="reason",
                            title="Reason",
                            kind="explanation",
                            language="",
                            path="",
                            basis="discussion",
                            content="Keep the other values unchanged.",
                            source_ids=[observed.id],
                            annotations=[],
                            nodes=[],
                            edges=[],
                        ),
                    ],
                ),
                snapshot,
                "deep",
                Cancellation(),
                lambda message: None,
            )

        after = before.replace("value_12 = 12", "value_12 = 120").replace("value_62 = 62", "value_62 = 620")
        publish(c, response(after, "Update values 12 and 62"))
        c.browser.select_type(WORK, follow=True)
        c.show_selected_output()
        c.code_text.finish_document_layout()
        checks["source_resolved"] = c.current_artifact().kind == "patch"
        checks["default_inline_diff"] = c.code_text.code_document.diff
        checks["deleted_source_visible"] = [r.text for r in c.code_text.code_document.rows if r.kind == "remove"] == ["value_12 = 12", "value_62 = 62"]
        checks["no_diff_navigation"] = not any(hasattr(c, name) for name in ("diff_selector", "previous_change", "next_change"))
        checks["supporting_notes_visible_document"] = "Keep the other values unchanged." in str(c.code_text.string())
        checks["clean_copy_preserved"] = c.copy_text() == after
        c.page_output(1)
        checks["ordinary_paging_holds"] = c.browser.frozen and c.code_scroll.contentView().bounds().origin.y > 0
        c.save_view_image(DIRECTORY / "inline-diff.png")
        c.latestOutput_(None)
        event = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, -200)
        c.code_scroll.scrollWheel_(A.NSEvent.eventWithCGEvent_(event))
        held = c.browser.visible.id
        checks["wheel_holds"] = c.browser.frozen
        publish(c, response(after.replace("value_20 = 20", "value_20 = 200"), "Update another value"))
        checks["wheel_preserves_version"] = c.browser.visible.id == held
        c.latestOutput_(None)
        c.code_text.set_document(code_document(before, comments=False), "python", "anchor.py")
        row = next(rect for row, rect in c.code_text.row_rects() if row.new_line == 40)
        c.code_scroll.contentView().scrollToPoint_((0, row.origin.y))
        extended = "\n".join(f"new_value_{i} = {i}" for i in range(10)) + "\n" + before
        c.code_text.set_document(code_document(extended, comments=False), "python", "anchor.py")
        clip = c.code_scroll.contentView().bounds()
        visible = [
            row.text
            for row, rect in c.code_text.visible_row_rects()
            if rect.origin.y + rect.size.height > clip.origin.y and rect.origin.y < clip.origin.y + clip.size.height
        ]
        checks["reading_anchor_preserved"] = visible[0] == "value_40 = 40"
        c.latestOutput_(None)
        job = Job("synthetic-stream-change", snapshot, "deep", Cancellation())
        c.coordinator.lane_jobs["deep"] = job
        c.coordinator.active_lanes = {"deep"}
        draft = dict(
            key="values",
            title="Update value 12",
            presentation="code",
            content=after,
            complete=True,
            source_ids=[observed.id],
            path="values.py",
            language="python",
            basis="observed_fragment",
        )
        c.handle_event(
            dict(
                type="progress",
                request_id=job.request_id,
                lane="deep",
                job=job,
                message="Work draft: " + json.dumps(draft),
            )
        )
        checks["draft_changes_visible"] = not c.code_scroll.isHidden() and c.code_text.code_document.diff and any(
            row.kind == "remove" for row in c.code_text.code_document.rows)
        c.save_view_image(DIRECTORY / "streaming-changes.png")
        c.page_output(1)
        held_text = str(c.code_text.string())
        c.handle_event(
            dict(
                type="progress",
                request_id=job.request_id,
                lane="deep",
                job=job,
                message="Work draft: " + json.dumps({**draft, "content": after + "\nextra = 1"}),
            )
        )
        checks["midi_page_holds_draft"] = str(c.code_text.string()) == held_text and c.held_work_preview is not None
        c.latestOutput_(None)
        c.set_click_through(True)
        c.save_view_image(DIRECTORY / "transparent-changes.png")
        checks["transparent_text_opaque"] = c.window.alphaValue() == 1
        c.set_click_through(False)
        c.work_preview = c.held_work_preview = c.displayed_work_preview = None
        explanation = response(after, "Retain supporting prose")
        explanation.artifacts = [item for item in explanation.artifacts if item.kind == "explanation"]
        explanation.artifacts.append(explanation.artifacts[0].model_copy(update={
            "id": "additional-note", "title": "Next step", "content": "Read both pieces of guidance."}))
        publish(c, explanation)
        c.browser.select_type(WORK, follow=True)
        c.show_selected_output()
        checks["supporting_prose_visible"] = all(text in str(c.body.string()) for text in (
            "Keep the other values unchanged.", "Read both pieces of guidance."))
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.02))
        (DIRECTORY / "result.json").write_text(
            json.dumps(dict(checks=checks, passed=all(checks.values()), model_calls=0, capture_calls=0), indent=2)
        )
        print(json.dumps(checks, indent=2))
        assert all(checks.values()), checks
    finally:
        c.shutdown()


if __name__ == "__main__":
    with objc.autorelease_pool():
        run()
