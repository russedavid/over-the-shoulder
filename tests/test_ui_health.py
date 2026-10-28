import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from otsc.ui_health import UIWatchdog


class UIHealthTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "AppKit run-loop integration")
    def test_heartbeat_runs_while_appkit_is_tracking_mouse_input(self):
        import AppKit as A
        from Foundation import NSDate, NSRunLoop

        from otsc.app import Controller
        from otsc.telemetry import TraceStore

        A.NSApplication.sharedApplication()
        with tempfile.TemporaryDirectory() as temp:
            controller = Controller.alloc().init()
            controller.closed, controller.demo = False, False
            controller.trace = TraceStore(directory=temp, enabled=False)
            controller.trace.enabled = True
            controller.configure_ui_watchdog()
            started = controller.ui_watchdog.last_heartbeat
            try:
                end = time.monotonic() + .8
                while time.monotonic() < end:
                    NSRunLoop.currentRunLoop().runMode_beforeDate_(
                        A.NSEventTrackingRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(.1))
                self.assertGreater(controller.ui_watchdog.last_heartbeat, started + .3)
            finally:
                controller.demo = True
                controller.configure_ui_watchdog()

    def test_stalls_capture_stacks_without_values_and_keep_only_three_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            now, trace = [0.0], Mock()
            watchdog = UIWatchdog(trace, directory=temp, clock=lambda: now[0], start=False)
            private_text = "synthetic-captured-text-must-not-be-recorded"
            self.assertFalse(watchdog.sample())
            for _ in range(4):
                now[0] += 6
                self.assertTrue(watchdog.sample())
                self.assertFalse(watchdog.sample())
                watchdog.heartbeat()
            reports = list(Path(temp).glob("stall-*.txt"))
            self.assertEqual(len(reports), 3)
            for report in reports:
                text = report.read_text()
                self.assertNotIn(private_text, text)
                self.assertIn("test_stalls_capture_stacks", text)
                self.assertEqual(json.loads(text.splitlines()[0])["heartbeat_delayed_seconds"], 6)
                self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            watchdog.close()
            now[0] += 10
            self.assertFalse(watchdog.sample())

    def test_normal_heartbeats_do_not_write_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            now = [0.0]
            watchdog = UIWatchdog(Mock(), directory=temp, clock=lambda: now[0], start=False)
            for _ in range(20):
                now[0] += .5
                watchdog.heartbeat()
                self.assertFalse(watchdog.sample())
            self.assertEqual(list(Path(temp).iterdir()), [])
            watchdog.close()
