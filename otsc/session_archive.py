"""Append accepted task text and outputs before the live context/history expires."""

import json
import os
import queue
import re
import threading
import time
from pathlib import Path

from otsc.privacy import app_directory, private_directory


class SessionArchive:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else app_directory() / "sessions"
        self.queue = queue.Queue(maxsize=1024)
        self.stopped = threading.Event()
        self.error = ""
        self.worker = threading.Thread(target=self.run, name="otsc-session-archive", daemon=True)
        self.worker.start()

    def record(self, session_id, event, value):
        if self.stopped.is_set():
            return
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            self.error = "Invalid session identifier"
            return
        try:
            payload = json.dumps({"version": 1, "at": time.time(), "event": event,
                                  "session_id": session_id, "data": value}, ensure_ascii=True).encode() + b"\n"
        except (ValueError, TypeError, RecursionError):
            self.error = "A session record could not be serialized; assistance remains available"
            return
        try:
            self.queue.put_nowait(("record", session_id, payload))
        except queue.Full:
            self.error = "Session storage could not keep up; some text was not saved"

    def observation(self, session_id, observation):
        self.record(session_id, "observation", observation.model_dump(mode="json", exclude={"image_path"}))

    def output(self, output):
        self.record(output.session_id, "output", output.model_dump(mode="json"))

    def checkpoint(self, session_id, document):
        if self.stopped.is_set() or not re.fullmatch(r"[0-9a-f]{32}", session_id):
            return False
        try:
            self.queue.put_nowait(("checkpoint", session_id, document.model_copy(deep=True)))
            return True
        except queue.Full:
            self.error = "Session storage could not keep up; the checkpoint was not saved"
            return False

    def run(self):
        while not self.stopped.is_set() or not self.queue.empty():
            try:
                kind, session_id, payload = self.queue.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                while True:
                    try:
                        private_directory(self.directory)
                        if kind == "checkpoint":
                            from otsc.sessions import save_session

                            save_session(payload, self.directory / ("autosave-" + session_id + ".json"))
                            break
                        path = self.directory / ("session-" + session_id + ".jsonl")
                        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                        with os.fdopen(os.open(path, flags, 0o600), "ab") as stream:
                            stream.write(payload)
                            stream.flush()
                            os.fsync(stream.fileno())
                        break
                    except OSError:
                        self.error = "Session storage failed; check disk space and folder access"
                        if self.stopped.wait(1):
                            break
                    except ValueError:
                        self.error = "The checkpoint exceeded its storage limit; the separate text archive remains available"
                        break
            finally:
                self.queue.task_done()

    def close(self):
        self.stopped.set()
        self.worker.join(timeout=3)
        if self.worker.is_alive() or self.queue.unfinished_tasks:
            self.error = "Session storage did not finish flushing"
