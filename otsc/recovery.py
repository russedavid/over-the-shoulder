"""Local rolling checkpoints and an external monitor for a stalled native UI."""

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

from otsc.privacy import app_directory, atomic_private_write, private_directory
from otsc.window_state import WindowPlacement

RECOVERY_LIMIT = 64_000_000
STALL_SECONDS = 20.0
STARTUP_SECONDS = 60.0
COMPLETED_RUNS = 3


def retain_finished_run(directory, *, clean_exit):
    """Keep a bounded post-session review history without touching active runs."""
    directory = Path(directory)
    if clean_exit and not any((directory / name).exists() for name in ("current.json", "previous.json")):
        shutil.rmtree(directory, ignore_errors=True)
        return
    try:
        atomic_private_write(directory / "finished.json", json.dumps({"at": time.time(), "clean_exit": clean_exit}))
        completed = sorted((path for path in directory.parent.glob("*/finished.json") if not path.is_symlink()),
                           key=lambda path: path.stat().st_mtime, reverse=True)
        for marker in completed[COMPLETED_RUNS:]:
            if not marker.parent.is_symlink():
                shutil.rmtree(marker.parent)
    except OSError:
        pass  # Retention failure must not remove the most recent checkpoint.


def load_recovery(directory):
    from otsc.sessions import load_session

    for name in ("current.json", "previous.json"):
        try:
            return load_session(Path(directory) / name, max_bytes=RECOVERY_LIMIT)
        except (OSError, ValueError):
            continue
    raise ValueError("No complete recovery checkpoint is available")


def load_placement(directory=None):
    try:
        path = (Path(directory) if directory else app_directory()) / "window.json"
        return WindowPlacement.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return None


class RecoveryWriter:
    """Coalesce writes off the UI thread; keep the last two complete checkpoints."""

    def __init__(self, directory=None, *, storage=None):
        self.directory = Path(directory) if directory else None
        self.storage = Path(storage) if storage else app_directory()
        self.condition = threading.Condition()
        self.pending = {}
        self.closed = False
        self.error = ""
        self.thread = threading.Thread(target=self.run, name="otsc-recovery-writer", daemon=True)
        self.thread.start()

    def submit(self, *, placement=None, document=None):
        # UI objects never cross threads. The document is copied before enqueueing.
        with self.condition:
            if self.closed:
                return
            if placement is not None:
                self.pending["placement"] = placement.model_copy(deep=True)
            if document is not None and self.directory:
                self.pending["document"] = document.model_copy(deep=True)
            self.condition.notify()

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.closed)
                if not self.pending:
                    return
                pending, self.pending = self.pending, {}
            try:
                if "placement" in pending:
                    atomic_private_write(self.storage / "window.json", pending["placement"].model_dump_json())
                if "document" in pending:
                    payload = pending["document"].model_dump_json().encode()
                    if len(payload) > RECOVERY_LIMIT:
                        raise ValueError("Recovery checkpoint exceeds 64 MB")
                    current = self.directory / "current.json"
                    if current.exists():
                        # A damaged current file must not displace the valid fallback.
                        from otsc.sessions import load_session
                        try:
                            load_session(current, max_bytes=RECOVERY_LIMIT)
                        except (OSError, ValueError):
                            pass
                        else:
                            atomic_private_write(self.directory / "previous.json", current.read_bytes())
                    atomic_private_write(current, payload)
                self.error = ""
            except (OSError, ValueError) as error:
                self.error = type(error).__name__

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join(timeout=3)


class HeartbeatDeadline:
    def __init__(self, now, *, timeout=STALL_SECONDS, startup=STARTUP_SECONDS):
        self.last = self.polled = now
        self.timeout, self.startup, self.ready = timeout, startup, False

    def sample(self, now, heartbeat=False):
        # Suspension/sleep delays both processes. Allow a full interval after wake.
        if now - self.polled > 5:
            self.last = now
        self.polled = now
        if heartbeat:
            self.last, self.ready = now, True
        return now - self.last >= (self.timeout if self.ready else self.startup)


def send_heartbeat(fd, message=b"H"):
    if fd is None:
        return
    try:
        os.write(fd, message)
    except (BlockingIOError, BrokenPipeError, OSError):
        pass


def stop_process(process):
    if process.poll() is not None:
        return
    # The child owns a new process group. Never signal a PID read from saved data.
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=3)
    except ProcessLookupError:
        pass


def supervise(arguments, *, command=None, directory=None, timeout=STALL_SECONDS, startup=STARTUP_SECONDS):
    """Only the UI child is restarted. Ctrl-C, Quit, and normal exit stop the app."""
    directory = private_directory(Path(directory) if directory else app_directory() / "recovery" / uuid4().hex)
    command = command or [sys.executable, str(Path(__file__).resolve().parents[1] / "ots.py")]
    stopped, restarts = threading.Event(), deque()
    previous_handlers = {}
    for number in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[number] = signal.signal(number, lambda *_: stopped.set())
    process, recovering, clean_exit = None, False, False
    try:
        while not stopped.is_set():
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)
            child_arguments = [*command, *arguments, "--recovery-fd", str(write_fd),
                               "--recovery-directory", str(directory)]
            if recovering:
                child_arguments.append("--recover-session")
            try:
                process = subprocess.Popen(child_arguments, pass_fds=(write_fd,), start_new_session=True)
            finally:
                os.close(write_fd)
            deadline = HeartbeatDeadline(time.monotonic(), timeout=timeout, startup=startup)
            quitting, enabled = False, True
            try:
                while not stopped.is_set():
                    ready, _, _ = select.select([read_fd], [], [], .25)
                    data = os.read(read_fd, 4096) if ready else b""
                    quitting = quitting or b"Q" in data
                    for value in data:
                        if value in (ord("D"), ord("E")):
                            enabled = value == ord("E")
                    code = process.poll()
                    if code is not None:
                        if code == 0 or quitting or not enabled:
                            clean_exit = code == 0 or quitting
                            return code
                        break
                    expired = deadline.sample(time.monotonic(), heartbeat=b"H" in data)
                    if expired and enabled:
                        if quitting:
                            stop_process(process)
                            clean_exit = True
                            return 0
                        print("OTSC stopped responding. Restarting from the latest local checkpoint…", flush=True)
                        stop_process(process)
                        break
            finally:
                os.close(read_fd)
            if stopped.is_set():
                break
            now = time.monotonic()
            while restarts and now - restarts[0] > 600:
                restarts.popleft()
            if len(restarts) >= 2:
                print("OTSC stopped after two recovery attempts. The recovery checkpoint has been kept.", flush=True)
                return 1
            restarts.append(now)
            recovering = True
        return 130
    finally:
        if process:
            stop_process(process)
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)
        retain_finished_run(directory, clean_exit=clean_exit)
