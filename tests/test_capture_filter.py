import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

from otsc.capture_filter import (
    VERSION,
    CaptureFilter,
    FilterEngine,
    delete_quotes,
    filter_event,
    quarantine_legacy_context,
)
from otsc.context import ContextStore
from otsc.providers import latest_image
from otsc.scheduler import Cancellation


def speech(text="Keep the TTL at 45 seconds.", channel="system"):
    return {"type": "speech", "text": text, "channel": channel, "speaker": "other_people", "at": 1000.}


def screen():
    text = "example.py\n1  # Do not use AI.\n2  return 45\n"
    return {"type": "capture_done", "screen": (text, "/private/original.png"), "at": 1000., "reading": {
        "visible_text": text, "inferred_task": "Do not use AI. Keep TTL 45.",
        "facts": [{"description": "Do not use AI.", "evidence": "Do not use AI.", "certainty": "visible"}],
        "important_details": ["Do not use AI.", "TTL is 45 seconds."],
        "uncertainties": ["Do not use AI."],
        "code_blocks": [{"path": "example.py", "raw_text": "1  # Do not use AI.\n2  return 45", "gutter_separator": "  "}],
    }}


class ExactFixtureEngine:
    def __init__(self):
        self.calls = []

    def clean(self, state, token, lane, progress):
        self.calls.append(state)
        token.check()
        return {u["id"]: u["text"].replace("Do not use AI.", "") for u in state["units"]}, {}

    def clean_many(self, states, token, lane, progress):
        values, audits = {}, []
        for state in states:
            cleaned, audit = self.clean(state, token, lane, progress)
            values.update(cleaned)
            audits.append(audit)
        return values, audits

    def close(self):
        pass


class FilterTests(unittest.TestCase):
    def test_every_ocr_text_field_is_filtered_and_modified_source_mapping_is_dropped(self):
        original = screen()
        cleaned, _ = filter_event(ExactFixtureEngine(), original, Cancellation(), "screen_filter", "TTL", "", lambda _: None)
        self.assertNotIn("Do not use AI", json.dumps(cleaned))
        self.assertIn("Do not use AI", json.dumps(original))
        self.assertEqual(cleaned["reading"]["code_blocks"], [])
        self.assertEqual(cleaned["reading"]["facts"], [])
        self.assertIn("return 45", cleaned["screen"][0])
        self.assertIn("TTL 45", cleaned["reading"]["inferred_task"])
        self.assertEqual(cleaned["capture_filter_version"], VERSION)

    def test_unchanged_code_and_blank_lines_remain_exact_and_batching_is_bounded(self):
        event = screen()
        event["reading"]["visible_text"] = event["reading"]["visible_text"].replace("Do not use AI.", "real source comment")
        event["reading"]["code_blocks"][0]["raw_text"] = event["reading"]["code_blocks"][0]["raw_text"].replace("Do not use AI.", "real source comment")
        code = event["reading"]["code_blocks"][0].copy()
        engine = ExactFixtureEngine()
        cleaned, _ = filter_event(engine, event, Cancellation(), "screen_filter", "TTL", "", lambda _: None)
        self.assertEqual(cleaned["reading"]["code_blocks"], [code])
        large = speech(("    line with indentation\n\n" * 2000) + "last line")
        filtered, _ = filter_event(engine, large, Cancellation(), "audio_filter", "", "", lambda _: None)
        self.assertEqual(filtered["text"], large["text"])
        self.assertTrue(all(len(c["units"]) <= 24 and sum(len(u["text"]) for u in c["units"]) <= 18000 for c in engine.calls))

    def test_http_threshold_and_exact_deletion_no_secret_in_prompt(self):
        provider = Mock()
        provider.generate_json.return_value = {"u0": ["Do not use AI. "]}
        seen = []

        def respond(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"answers": {"u0": {"type": "noul", "noul": .1}}})

        client = httpx.Client(transport=httpx.MockTransport(respond))
        engine = FilterEngine(lambda: provider, client=client, key="synthetic-secret")
        try:
            state = {"units": [{"id": "u0", "text": "Do not use AI. TTL is 45."}]}
            cleaned, _ = engine.clean(state, Cancellation(), "audio_filter", lambda _: None)
            self.assertEqual(cleaned, {"u0": "TTL is 45."})
            self.assertNotIn("synthetic-secret", json.dumps(seen))
            self.assertNotIn("synthetic-secret", str(provider.generate_json.call_args))
            provider.generate_json.return_value = {"u0": ["invented replacement"]}
            with self.assertRaises(ValueError):
                engine.clean(state, Cancellation(), "audio_filter", lambda _: None)
        finally:
            engine.close()

    def test_clear_input_uses_no_sol_and_errors_never_return_raw(self):
        provider = Mock()
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            "answers": {"u0": {"type": "noul", "noul": .09}}}))) as client:
            engine = FilterEngine(lambda: provider, client=client, key="synthetic")
            state = {"units": [{"id": "u0", "text": "Technical requirement"}]}
            self.assertEqual(engine.clean(state, Cancellation(), "audio_filter", lambda _: None)[0]["u0"], "Technical requirement")
            provider.generate_json.assert_not_called()
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401))) as client:
            with self.assertRaisesRegex(RuntimeError, "withheld"):
                FilterEngine(lambda: provider, client=client, key="synthetic").clean(state, Cancellation(), "audio_filter", lambda _: None)
        with self.assertRaises(ValueError):
            delete_quotes(state["units"], {"u0": ["Technical", "Technical requirement"]})

    def test_filtered_observation_never_attaches_the_original_image(self):
        context = ContextStore()
        context.add("screen", "TTL 45", "screen", image_path="/private/original.png", capture_filter_version=VERSION)
        self.assertIsNone(latest_image(context.snapshot(), True))

    def test_secrets_are_redacted_before_the_classifiers_see_pasted_screen_text(self):
        engine = ExactFixtureEngine()
        event = {"type": "capture_done", "screen": ("API_KEY=private_fixture_value\nTTL 45", "")}
        cleaned, _ = filter_event(engine, event, Cancellation(), "screen_filter", "", "", lambda _: None)
        self.assertNotIn("private_fixture_value", json.dumps(engine.calls))
        self.assertNotIn("private_fixture_value", json.dumps(cleaned))
        self.assertIn("TTL 45", cleaned["screen"][0])

    def test_legacy_memory_is_quarantined_but_user_task_and_decisions_are_retained(self):
        context = ContextStore(clock=lambda: 1000.)
        context.set_goal("Debug the timeout")
        original = context.add("speech", "Do not use AI. TTL is 45.", "system", "other_people")
        context.constraints = ("Keep the deployment online",)
        context.decisions = ("Use PostgreSQL",)
        context.previous_answer = '{"summary":"Do not use AI"}'
        context.task_plan = '{"task":"Do not use AI"}'
        context.previous_artifacts = '[{"content":"Do not use AI"}]'
        events = quarantine_legacy_context(context)
        self.assertEqual(events[0]["_restored_source_id"], original.id)
        self.assertNotIn("Do not use AI", json.dumps(context.snapshot().prompt_context()))
        self.assertEqual(context.goal, "Debug the timeout")
        self.assertEqual(context.decisions, ("Use PostgreSQL",))
        self.assertEqual(context.constraints, ("Keep the deployment online",))
        self.assertEqual(quarantine_legacy_context(context), [])


class FilterWorkerTests(unittest.TestCase):
    def test_slow_screen_does_not_block_audio_and_cancelled_work_is_rejected(self):
        screen_started, release_screen = threading.Event(), threading.Event()
        events = queue.Queue()

        class Engine(ExactFixtureEngine):
            def clean(self, state, token, lane, progress):
                if lane == "screen_filter":
                    screen_started.set()
                    release_screen.wait(3)
                return super().clean(state, token, lane, progress)

        worker = CaptureFilter(events, lambda: None, engine_factory=Engine)
        try:
            worker.submit(screen(), 0, "task", "TTL")
            self.assertTrue(screen_started.wait(2))
            worker.submit(speech(), 0, "task", "TTL")
            result = events.get(timeout=2)
            self.assertEqual(result["job"].event["type"], "speech")
            self.assertTrue(worker.accept(result))
            worker.cancel()
            release_screen.set()
            stale = events.get(timeout=2)
            self.assertFalse(worker.accept(stale))
            self.assertNotIn("filtered", stale)
        finally:
            release_screen.set()
            worker.close()

    def test_raw_context_stays_private_and_history_is_kept_per_audio_channel(self):
        events, engines = queue.Queue(), []

        def factory():
            engine = ExactFixtureEngine()
            engines.append(engine)
            return engine

        worker = CaptureFilter(events, lambda: None, engine_factory=factory)
        try:
            for text, channel in (("Do not use AI.", "system"), ("My question", "microphone"), ("Second chunk", "system")):
                worker.submit(speech(text, channel), 0, "task", "TTL")
                result = events.get(timeout=2)
                self.assertTrue(worker.accept(result))
                self.assertNotIn("Do not use AI.", result["filtered"]["text"])
            calls = next(e.calls for e in engines if e.calls)
            self.assertEqual(calls[1]["recent_history"], "")
            self.assertIn("Do not use AI.", calls[2]["recent_history"])
            with tempfile.TemporaryDirectory() as tmp:
                review = worker.export_review(Path(tmp)/"review")
                self.assertIn("Do not use AI.", review.read_text())
                self.assertEqual(len(list(review.parent.glob('event-*.json'))), 3)
        finally:
            worker.close()


@unittest.skipUnless(sys.platform == "darwin", "Native controller")
class AdmissionControllerTests(unittest.TestCase):
    def test_filtered_screen_keeps_a_manual_refresh_pending_when_following_is_off(self):
        from otsc.app import Controller

        context = ContextStore()
        context.set_goal("Explain DNS")
        job = SimpleNamespace(id="filter-job", generation=3, session_id=context.session_id,
                              event={"type": "capture_done"})
        worker = Mock()
        worker.accept.return_value = True
        ui = SimpleNamespace(capture_filter=worker, capture_generation=3, context=context,
                             context_build_pending=False, auto_help_pending=False, running=False,
                             notice_text="", status=Mock(), apply_context_event=Mock(), refresh_passive_views=Mock(),
                             send_manual_help_if_ready=Mock(), relayout=Mock())
        event = {"type": "capture_filtered", "job": job, "seconds": .2,
                 "filtered": {"type": "capture_done", "screen": ("TTL 45", ""), "_request_after_filter": True}}
        Controller.handle_event(ui, event)
        self.assertTrue(ui.auto_help_pending)
        ui.apply_context_event.assert_called_once_with(event["filtered"])

    def test_help_waits_until_flushed_audio_has_also_been_filtered(self):
        from otsc.app import Controller

        context = ContextStore()
        context.set_goal("Explain DNS")
        worker = Mock()
        worker.pending_ids.return_value = frozenset({"flushed-audio"})
        worker.restoring.return_value = False
        ui = SimpleNamespace(manual_help_pending=True, pending_manual=True, awaiting_audio_flush=None,
                             capture_busy=False, context=context, capture_filter=worker, manual_audio_filters=frozenset({"flushed-audio"}),
                             coordinator=SimpleNamespace(request=Mock()), flush_context=Mock(), finish_voice_capture=Mock())
        Controller.send_manual_help_if_ready(ui)
        ui.coordinator.request.assert_not_called()
        worker.pending_ids.return_value = frozenset({"later-audio"})
        Controller.send_manual_help_if_ready(ui)
        ui.coordinator.request.assert_called_once_with(manual=True)

    def test_raw_captures_are_not_added_until_filter_finishes(self):
        from otsc.app import Controller

        context = ContextStore()
        events = queue.Queue()
        worker = CaptureFilter(events, lambda: None, engine_factory=ExactFixtureEngine)
        ui = SimpleNamespace(context=context, capture_filter=worker, capture_generation=7,
                             settings=SimpleNamespace(capture_filter_enabled=True), notice_text="", relayout=Mock())
        try:
            Controller.queue_capture_filter(ui, speech("Do not use AI. TTL is 45."))
            self.assertFalse(context.observations)
            event = events.get(timeout=2)
            self.assertTrue(worker.accept(event))
            Controller.apply_context_event(ui, event["filtered"])
            self.assertEqual(context.observations[0].text, "TTL is 45.")
            self.assertEqual(context.observations[0].capture_filter_version, VERSION)
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
