"""Exercise a real frozen AppKit window and recovery, using synthetic text only."""

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otsc.privacy import private_directory, private_write
from otsc.recovery import RecoveryWriter, supervise


def worker(options, output):
    import AppKit as A
    from Foundation import NSMakeRect
    from PyObjCTools import AppHelper

    from otsc.app import Controller
    from otsc.models import Artifact, Assistance, LineAnnotation
    from otsc.native_smoke import publish
    from otsc.output_categories import WORK
    from otsc.window_state import capture_placement

    app = A.NSApplication.sharedApplication()
    options.demo, options.design_demo, options.smoke_test, options.disable_midi = True, False, str(output), True
    controller = Controller.alloc().initWithOptions_(options)
    controller.timer.invalidate()
    controller.options.smoke_test = None
    controller.coordinator.cancel()
    controller.recovery_writer = RecoveryWriter(options.recovery_directory)
    controller.configure_ui_watchdog()
    controller.window.setTitle_("OTSC — synthetic recovery check")
    app.setDelegate_(controller)

    def verify():
        expected = json.loads((output / "expected.json").read_text())
        try:
            actual = controller.capture_view_state().model_dump(mode="json")
            assert capture_placement(controller.window).model_dump(mode="json") == expected["view"]["window"], (actual, expected)
            assert actual["scroll"]["code"] == expected["view"]["scroll"]["code"], (actual["scroll"], expected["view"]["scroll"])
            assert actual["context_draft"] == expected["view"]["context_draft"]
            assert actual["click_through"]
            assert controller.browser.active_key == WORK and controller.browser.frozen
            assert controller.browser.current.cursor == expected["cursor"]
            assert len(controller.context.goal) > 10000
            assert controller.context.goal == expected["goal"]
            assert controller.context.session_id != expected["session_id"]
            assert not controller.running and not controller.audio and not controller.capture_busy
            assert controller.coordinator.current.artifacts[0].content == expected["latest_content"]
            assert len(controller.output_history.entries) == expected["history_count"]
            result = {"passed": True, "initial_pid": expected["pid"], "recovered_pid": os.getpid(),
                      "frame": actual["window"]["frame"], "code_scroll": actual["scroll"]["code"],
                      "pinned_history": True, "latest_context_preserved": True, "long_dossier_preserved": True,
                      "capture_paused": True, "model_calls": 0, "screen_or_audio_captures": 0,
                      "seconds_from_stall": time.time() - expected["stall_at"]}
            private_write(output / "report.json", json.dumps(result, indent=2))
            print(json.dumps(result), flush=True)
            controller.quit_(None)
        except Exception as error:
            private_write(output / "report.json", json.dumps({"passed": False, "error": repr(error)}, indent=2))
            controller.shutdown()
            os._exit(2)

    def freeze():
        controller.code_text.finish_document_layout()
        clip = controller.code_scroll.contentView()
        clip.scrollToPoint_((clip.bounds().origin.x, 850))
        controller.code_scroll.reflectScrolledClipView_(clip)
        controller.input.setString_("Unsent context for the next question")
        controller.set_click_through(True)
        controller.remember_window()
        controller.save_recovery_checkpoint(force=True)
        controller.recovery_writer.close()
        assert not controller.recovery_writer.error, controller.recovery_writer.error
        private_write(output / "expected.json", json.dumps({
            "pid": os.getpid(), "view": controller.capture_view_state().model_dump(mode="json"),
            "cursor": controller.browser.current.cursor, "goal": controller.context.goal,
            "session_id": controller.context.session_id, "history_count": len(controller.output_history.entries),
            "latest_content": controller.coordinator.current.artifacts[0].content, "stall_at": time.time(),
        }))
        print("Deliberately blocking the synthetic UI event loop", flush=True)
        time.sleep(60)

    if options.recover_session:
        AppHelper.callLater(.4, verify)
    else:
        controller.context.set_goal("Synthetic reference context. " * 500)
        controller.goal.setStringValue_(controller.context.goal)
        source = controller.context.observations[0].id
        for version in (1, 2):
            content = "\n".join(f"measurement_{number} = {number + version}" for number in range(300))
            artifact = Artifact(id="recovery-example", title="Example", kind="code", language="python", path="example.py",
                                basis="example", source_ids=[source], content=content, nodes=[], edges=[],
                                annotations=[LineAnnotation(line=number+1, explanation=f"Record measurement {number}.") for number in range(300)])
            response = Assistance(task="Recovery check", summary="", artifacts=[artifact], conversation=[], observed_files=[], open_questions=[])
            publish(controller, response)
        controller.browser.select_type(WORK, follow=True)
        controller.browser.move(-1)
        controller.show_selected_output()
        screen = A.NSScreen.screens()[-1].visibleFrame()
        controller.window.setFrame_display_(NSMakeRect(screen.origin.x+55, screen.origin.y+60,
                                                       min(1000, screen.size.width-110), min(700, screen.size.height-120)), False)
        controller.composer_open = True
        controller.relayout()
        AppHelper.callLater(.4, freeze)
    AppHelper.runEventLoop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--recovery-fd", type=int)
    parser.add_argument("--recovery-directory")
    parser.add_argument("--recover-session", action="store_true")
    options = parser.parse_args()
    output = private_directory(Path(options.output).resolve())
    os.environ["OTSC_DATA_DIR"] = str(output / "app-data")
    if options.recovery_fd is None:
        code = supervise(["--output", str(output)], command=[sys.executable, str(Path(__file__).resolve())],
                         directory=output / "run", timeout=2, startup=20)
        report = output / "report.json"
        if not report.exists() or not json.loads(report.read_text()).get("passed"):
            raise SystemExit("Native recovery check did not pass; inspect " + str(output))
        raise SystemExit(code)
    worker(options, output)


if __name__ == "__main__":
    main()
