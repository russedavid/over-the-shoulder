import io
import json
import queue
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from otsc.codex_server import CodexServer, read_events


class CodexTransportTests(unittest.TestCase):
    def test_large_input_echo_is_allowed_without_raising_the_answer_limit(self):
        event = {"method": "item/started", "params": {"item": {
            "type": "userMessage", "content": [{"type": "image", "url": "x" * 3_000_000}]}}}
        data = (json.dumps(event) + "\n").encode()
        proc = SimpleNamespace(stdout=io.BytesIO(data), poll=lambda: 0)
        messages = queue.Queue()
        read_events(proc, messages)
        metadata = messages.get_nowait()
        self.assertEqual(metadata["params"], {"event_bytes": len(data), "event_method": "item/started", "item_type": "userMessage"})
        self.assertEqual(messages.get_nowait(), event)
        self.assertIsInstance(messages.get_nowait(), RuntimeError)

    def test_oversized_frames_are_bounded_and_delivered_as_errors(self):
        source = io.BytesIO(b"x" * 100_000 + b"\n")
        proc = SimpleNamespace(stdout=source, poll=lambda: 0)
        messages = queue.Queue()
        with patch("otsc.codex_server.MAX_EVENT_BYTES", 4096):
            read_events(proc, messages)
        self.assertEqual(source.tell(), 4097)
        self.assertIn("exceeded 4096 bytes", str(messages.get_nowait()))

    def test_cancel_remains_prompt_when_a_request_is_blocked_writing(self):
        server = CodexServer()
        proc = subprocess.Popen([sys.executable, "-u", "-c",
                                 "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready'); time.sleep(30)"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        self.assertEqual(proc.stdout.readline(), b"ready\n")
        server.proc, server.identity = proc, "active"
        failures = []

        def write():
            try:
                server._send({"large_request": "x" * 4_000_000})
            except (OSError, ValueError) as error:
                failures.append(type(error).__name__)

        writer = threading.Thread(target=write, daemon=True)
        try:
            writer.start()
            writer.join(.1)
            self.assertTrue(writer.is_alive(), "The peer must actually block the write")
            server.close("previous", wait=False)
            self.assertIsNone(proc.poll(), "Stale cancellation must not stop the active process")
            started = time.monotonic()
            server.close("active", wait=False)
            self.assertLess(time.monotonic() - started, .2)
            self.assertIsNone(server.proc)
            writer.join(4)
            self.assertFalse(writer.is_alive())
            self.assertTrue(failures)
            proc.wait(timeout=1)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            writer.join(1)

    def test_reader_failure_terminates_peer_and_releases_blocked_write(self):
        server = CodexServer()
        proc = subprocess.Popen([sys.executable, "-u", "-c",
                                 "import sys,time; print('x' * 500000); time.sleep(30)"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        server.proc = proc
        messages = queue.Queue()
        failures = []

        def write():
            try:
                server._send({"large_request": "x" * 4_000_000})
            except (OSError, ValueError) as error:
                failures.append(type(error).__name__)

        writer = threading.Thread(target=write, daemon=True)
        try:
            writer.start()
            writer.join(.1)
            self.assertTrue(writer.is_alive())
            with patch("otsc.codex_server.MAX_EVENT_BYTES", 4096):
                reader = threading.Thread(target=read_events, args=(proc, messages))
                reader.start()
                reader.join(1)
            writer.join(1)
            self.assertFalse(reader.is_alive())
            self.assertFalse(writer.is_alive())
            self.assertTrue(failures)
            self.assertIn("exceeded 4096", str(messages.get_nowait()))
        finally:
            server.close()
