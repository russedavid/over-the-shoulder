import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from otsc.context import ContextStore
from otsc.recovery import (
    HeartbeatDeadline,
    RecoveryWriter,
    load_placement,
    load_recovery,
    retain_finished_run,
    supervise,
)
from otsc.sessions import checkpoint
from otsc.window_state import ViewCheckpoint, WindowPlacement, fitted_frame


class RecoveryTests(unittest.TestCase):
    def test_finished_runs_are_kept_until_explicit_deletion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            active = root / "active"
            active.mkdir()
            (active / "current.json").write_text("active session")
            for number in range(4):
                directory = root / str(number)
                writer = RecoveryWriter(directory, storage=root)
                writer.submit(document=self.document(f"Finished task {number}"))
                writer.close()
                retain_finished_run(directory, clean_exit=True)
                time.sleep(.01)
            self.assertEqual(load_recovery(root / "0").context.goal, "Finished task 0")
            self.assertTrue(active.exists())
            self.assertEqual(load_recovery(root / "3").context.goal, "Finished task 3")
            self.assertEqual(len(list(root.glob("*/finished.json"))), 4)

    def document(self, goal="A synthetic task"):
        context = ContextStore()
        context.set_goal(goal)
        context.add("speech", "Keep the existing interface", "system", "other_people")
        return checkpoint(context, SimpleNamespace(current=None, history=[], pinned=False))

    def test_checkpoint_retains_long_dossier_view_and_last_valid_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            writer = RecoveryWriter(root / "recovery", storage=root)
            document = self.document("Dossier context. " * 800)
            document.view = ViewCheckpoint(window=WindowPlacement(frame=(-1200, 110, 1000, 700)),
                                           scroll={"code": (-42, 1250)}, comments=False,
                                           context_draft="An unsent question")
            writer.submit(document=document, placement=document.view.window)
            writer.close()
            self.assertEqual(writer.error, "")
            restored = load_recovery(root / "recovery")
            self.assertGreater(len(restored.context.goal), 10000)
            self.assertEqual(restored.view, document.view)
            self.assertEqual(load_placement(root), document.view.window)
            self.assertEqual((root / "recovery/current.json").stat().st_mode & 0o777, 0o600)
            writer = RecoveryWriter(root / "recovery", storage=root)
            writer.submit(document=self.document("Later task state"))
            writer.close()
            (root / "recovery/current.json").write_text("Interrupted write")
            self.assertEqual(load_recovery(root / "recovery").context.goal, document.context.goal)
            # A corrupt current file must not replace the useful previous version.
            writer = RecoveryWriter(root / "recovery", storage=root)
            writer.submit(document=self.document("Third task state"))
            writer.close()
            (root / "recovery/current.json").write_text("Corrupt again")
            self.assertEqual(load_recovery(root / "recovery").context.goal, document.context.goal)

    def test_display_coordinates_preserved_moved_or_rehomed(self):
        screens = [{"id": "main", "frame": (0, 0, 1920, 1080), "visible": (0, 25, 1920, 1030)},
                   {"id": "left", "frame": (-1920, 0, 1920, 1080), "visible": (-1920, 25, 1920, 1030)}]
        placement = WindowPlacement(frame=(-1700, 100, 1050, 800), screen_id="left", screen_frame=screens[1]["frame"])
        self.assertEqual(fitted_frame(placement, screens), placement.frame)
        self.assertEqual(fitted_frame(placement, screens[:1]), (0, 100, 1050, 800))
        screens[1] = {"id": "left", "frame": (1920, 0, 1920, 1080), "visible": (1920, 25, 1920, 1030)}
        self.assertEqual(fitted_frame(placement, screens), (2140, 100, 1050, 800))

    def test_stall_deadline_requires_missing_ui_heartbeats_and_tolerates_sleep(self):
        monitor = HeartbeatDeadline(0, timeout=3, startup=6)
        for second in range(1, 6):
            self.assertFalse(monitor.sample(second))
        self.assertTrue(monitor.sample(6))
        self.assertFalse(monitor.sample(7, heartbeat=True))
        self.assertFalse(monitor.sample(8))
        self.assertFalse(monitor.sample(9))
        self.assertTrue(monitor.sample(10))
        self.assertFalse(monitor.sample(100))  # Both processes were suspended.
        self.assertFalse(monitor.sample(101, heartbeat=True))

    @unittest.skipUnless(os.name == "posix", "Owned process-group recovery")
    def test_external_monitor_restarts_a_frozen_process_and_stops_on_quit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "worker.py"
            marker = root / "restarted.txt"
            script.write_text(
                "import os, sys, time\n"
                "from pathlib import Path\n"
                "fd = int(sys.argv[sys.argv.index('--recovery-fd') + 1])\n"
                "os.write(fd, b'H')\n"
                "if '--recover-session' in sys.argv:\n"
                f"    Path({str(marker)!r}).write_text('recovered')\n"
                "    os.write(fd, b'Q')\n"
                "else:\n"
                "    time.sleep(30)\n"
            )
            started = time.monotonic()
            result = supervise([], command=[sys.executable, str(script)], directory=root / "run", timeout=.5, startup=2)
            self.assertEqual(result, 0)
            self.assertEqual(marker.read_text(), "recovered")
            self.assertLess(time.monotonic() - started, 4)
            self.assertTrue((root / "run" / "finished.json").exists())

    @unittest.skipUnless(os.name == "posix", "Signal and restart integration")
    def test_repeated_crashes_are_bounded_and_interrupt_does_not_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            failed = root / "failed.py"
            failed.write_text("import sys\nsys.exit(2)\n")
            self.assertEqual(supervise([], command=[sys.executable, str(failed)], directory=root / "crash"), 1)
            self.assertTrue((root / "crash").is_dir())
            runner = root / "parent.py"
            worker = root / "idle.py"
            marker = root / "launches.txt"
            worker.write_text("import time\nfrom pathlib import Path\n"
                              f"with Path({str(marker)!r}).open('a') as stream: stream.write('started\\n')\n"
                              "time.sleep(30)\n")
            runner.write_text("from otsc.recovery import supervise\nimport sys\n"
                              f"sys.exit(supervise([], command=[sys.executable, {str(worker)!r}], directory={str(root / 'stop')!r}))\n")
            environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
            parent = subprocess.Popen([sys.executable, str(runner)], env=environment)
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(marker.exists())
                parent.send_signal(signal.SIGINT)
                self.assertEqual(parent.wait(timeout=5), 130)
                self.assertEqual(marker.read_text().splitlines(), ["started"])
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait()
