"""Capture bounded Python stacks when the UI heartbeat stops advancing."""

import faulthandler
import json
import os
import threading
import time
from pathlib import Path

from otsc.privacy import app_directory, private_directory


class UIWatchdog:
    def __init__(self, trace, *, directory=None, timeout=5.0, clock=time.monotonic, start=True):
        self.trace, self.timeout, self.clock = trace, timeout, clock
        self.directory = Path(directory) if directory else app_directory() / "diagnostics" / "ui-stalls"
        self.last_heartbeat = clock()
        self.reported = False
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self.run, name="otsc-ui-watchdog", daemon=True)
            self.thread.start()

    def heartbeat(self):
        with self.lock:
            delayed = self.reported
            elapsed = self.clock() - self.last_heartbeat
            self.last_heartbeat, self.reported = self.clock(), False
        if delayed:
            self.trace.record("ui_resumed", elapsed_ms=round(elapsed * 1000))

    def sample(self):
        with self.lock:
            elapsed = self.clock() - self.last_heartbeat
            if self.stopped.is_set() or self.reported or elapsed < self.timeout:
                return False
            self.reported = True
        try:
            private_directory(self.directory)
            path = self.directory / f"stall-{time.time_ns()}.txt"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags, 0o600), "w") as stream:
                stream.write(json.dumps({"at": time.time(), "heartbeat_delayed_seconds": round(elapsed, 3),
                                         "note": "Python stacks only; no local variable values or captured content."}) + "\n")
                stream.flush()
                faulthandler.dump_traceback(file=stream, all_threads=True)
            for old in sorted(self.directory.glob("stall-*.txt"), reverse=True)[3:]:
                old.unlink()
            self.trace.record("ui_heartbeat_delayed", elapsed_ms=round(elapsed * 1000))
        except OSError:
            self.trace.record("diagnostics_error", error_type="StorageError")
        return True

    def run(self):
        while not self.stopped.wait(1):
            self.sample()

    def close(self):
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=1)
