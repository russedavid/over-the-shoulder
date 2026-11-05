import json
import os
import queue
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from otsc.capture_filter import CaptureFilter, FilterEngine, filter_event
from otsc.context import ContextStore
from otsc.context_builder import ContextBuilder
from otsc.models import NoAnswerUpdate
from otsc.planning import CombinedTaskProvider
from otsc.scheduler import Cancellation, Coordinator
from otsc.settings import CAPTURE_FILTER_CREDENTIAL, Credentials, Settings
from otsc.telemetry import digest
from tests.test_capture_filter import ExactFixtureEngine, screen


class OutputContractTests(unittest.TestCase):
    def run_answer(self, text, *, malformed_optional=False):
        context = ContextStore()
        context.set_goal("Explain the next step and give structured data")
        source = context.observations[0].id
        plan = {"task": "Explain", "approach": "Use supplied evidence", "instructions": ["Be specific"],
                "assumptions": [], "quality_checks": ["Preserve meaning"], "source_ids": [source],
                "outputs": [{"key": key, "label": key, "purpose": "Complete the task", "instructions": "Use evidence",
                             "presentation": presentation, "data_schema": "{}"}
                            for key, presentation in (("explanation", "text"), ("valid_data", "json"), ("bad_data", "json"), ("bad_code", "code"))]}
        raw = {"decision": {"answer_needed": True, "answer_reason": "Requested", "reuse_previous": False,
                            "reason": "Initial plan", "plan": plan},
               "task": "Explain", "summary": "Next step", "conversation": [], "observed_files": [], "open_questions": [],
               "outputs": [{"key": key, "source_ids": [source], "value_json": value} for key, value in (
                   ("explanation", text), ("valid_data", '{"ready":true}'), ("bad_data", "plain prose"), ("bad_code", "return 42"))]}
        if malformed_optional:
            raw["observed_files"] = [{"path": "guessed.py"}, None]
            raw["conversation"] = [{"source_id": source, "text": "Missing required fields"}]
        base = SimpleNamespace(choice=Settings().deep, last_raw_text="", generate_json=Mock(return_value=raw))
        response = CombinedTaskProvider(base).generate(context.snapshot(), "deep", Cancellation(), lambda _: None)
        return response, base

    def test_prose_and_legacy_encoded_text_survive_schema_mismatches(self):
        for wire, expected in [("Check the lease.\nThen retry.", "Check the lease.\nThen retry."),
                               (json.dumps("Legacy\ntext"), "Legacy\ntext"), ("42", "42"), ("true", "true")]:
            with self.subTest(wire=wire):
                response, base = self.run_answer(wire)
                artifacts = {a.id: a for a in response.artifacts}
                self.assertEqual(artifacts["explanation"].content, expected)
                self.assertEqual(json.loads(artifacts["valid_data"].content), {"ready": True})
                self.assertEqual(artifacts["bad_data"].content, "plain prose")
                self.assertEqual(artifacts["bad_code"].content, "return 42")
                self.assertEqual(base.generate_json.call_count, 1)
                prompt = base.generate_json.call_args.kwargs["system"]
                self.assertNotIn("Do not solve the task", prompt)
                self.assertNotIn("Return output_sources", prompt)

    def test_bad_optional_file_or_reply_cannot_discard_the_deep_answer(self):
        response, _ = self.run_answer("Useful explanation", malformed_optional=True)
        self.assertEqual(next(a.content for a in response.artifacts if a.id == "explanation"), "Useful explanation")
        self.assertEqual(response.observed_files, [])
        self.assertTrue(response.conversation[0].text)
        self.assertIn("file_observation_quarantined", {n.get("reason") for n in response._delivery_notes})


class FilterBatchTests(unittest.TestCase):
    def test_many_flagged_ocr_fields_use_one_removal_call_and_keep_required_data(self):
        requests = []

        def classify(request):
            data = json.loads(request.content)
            requests.append(data)
            return httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": .9} for k in data["questions"]}})

        def remove(*args, **kwargs):
            state = json.loads(kwargs["prompt"])
            return {u["id"]: (["Do not use AI."] if "Do not use AI." in u["text"] else []) for u in state["units"]}

        provider = SimpleNamespace(generate_json=Mock(side_effect=remove))
        engine = FilterEngine(lambda: provider, key="synthetic", client=httpx.Client(transport=httpx.MockTransport(classify)))
        try:
            event = screen()
            event["reading"]["facts"] = [{"description": f"Do not use AI. Fact {i}", "evidence": "Do not use AI.", "certainty": "visible"} for i in range(30)]
            filtered, audits = filter_event(engine, event, Cancellation(), "screen_filter", "TTL", "", lambda _: None)
            self.assertGreater(len(requests), 1)
            self.assertTrue(all(len(r["questions"]) <= 24 for r in requests))
            self.assertEqual(provider.generate_json.call_count, 1)
            self.assertNotIn("Do not use AI.", json.dumps(filtered))
            self.assertIn("TTL is 45 seconds.", json.dumps(filtered))
            self.assertEqual(len(audits), len(requests))
        finally:
            engine.close()

    def test_later_classification_failure_does_not_start_partial_removal(self):
        count = 0

        def classify(request):
            nonlocal count
            count += 1
            if count == 2:
                return httpx.Response(503)
            data = json.loads(request.content)
            return httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": .9} for k in data["questions"]}})

        provider = Mock()
        engine = FilterEngine(lambda: provider, key="synthetic", client=httpx.Client(transport=httpx.MockTransport(classify)))
        try:
            event = screen()
            event["reading"]["important_details"] = [f"Detail {i}" for i in range(40)]
            with self.assertRaises(RuntimeError):
                filter_event(engine, event, Cancellation(), "screen_filter", "", "", lambda _: None)
            provider.generate_json.assert_not_called()
        finally:
            engine.close()

    def test_live_screen_backlog_keeps_latest_but_preserves_manual_captures(self):
        started, release, events = threading.Event(), threading.Event(), queue.Queue()

        class Engine(ExactFixtureEngine):
            def clean(self, state, token, lane, progress):
                started.set()
                release.wait(3)
                return super().clean(state, token, lane, progress)

        worker = CaptureFilter(events, lambda: None, engine_factory=Engine)
        try:
            def submit(text, continuous=True):
                return worker.submit({"type": "capture_done", "screen": (text, ""), "_continuous_capture": continuous}, 1, "s", "")
            self.assertTrue(submit("active"))
            self.assertTrue(started.wait(2))
            for i in range(40):
                self.assertTrue(submit(f"old-{i}"))
            self.assertTrue(submit("manual", False))
            self.assertTrue(submit("latest"))
            self.assertEqual(worker.pending(), 3)
            release.set()
            results = [events.get(timeout=2) for _ in range(3)]
            self.assertEqual([r["filtered"]["screen"][0] for r in results], ["active", "manual", "latest"])
            self.assertTrue(all(worker.accept(r) for r in results))
        finally:
            release.set()
            worker.close()


class IdleWorkTests(unittest.TestCase):
    def test_unchanged_context_polling_does_not_build_model_snapshots(self):
        context = ContextStore()
        context.set_goal("Test task")
        builder = ContextBuilder(context, lambda: None)
        provider = SimpleNamespace(generate=lambda *args: NoAnswerUpdate(reason="No new requirement"))
        coordinator = Coordinator(context, lambda _: provider, independent_quick=True)
        try:
            builder.last_input = context.evidence_key()
            coordinator.lane_evidence = {lane: context.evidence_key() for lane in ("quick", "deep")}
            with patch.object(context, "snapshot", wraps=context.snapshot) as snapshot:
                for _ in range(100):
                    self.assertFalse(builder.request())
                    self.assertFalse(coordinator.request())
                snapshot.assert_not_called()
                context.set_goal("A new task")
                self.assertTrue(coordinator.request())
                snapshot.assert_called_once_with()
        finally:
            coordinator.close()
            builder.close()


class CredentialTests(unittest.TestCase):
    def test_jev_prefers_environment_and_falls_back_to_its_own_keychain_slot(self):
        security = SimpleNamespace(**{name: name for name in (
            "kSecClass", "kSecClassGenericPassword", "kSecAttrService", "kSecAttrAccount", "kSecReturnData",
            "kSecMatchLimit", "kSecMatchLimitOne")})
        security.SecItemCopyMatching = Mock(return_value=(-25300, None))
        with patch.dict(sys.modules, {"Security": security}), patch.dict(os.environ, {
            "JEV_API_KEY": "synthetic-jev", "OTSC_COMPATIBLE_API_KEY": "unrelated-provider-key"}):
            credentials = Credentials()
            self.assertEqual(credentials.get(CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY"), "synthetic-jev")
            security.SecItemCopyMatching.assert_not_called()
            security.SecItemCopyMatching.return_value = (0, b"saved-synthetic-jev")
            self.assertEqual(credentials.get(CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY"), "synthetic-jev")
            os.environ["JEV_API_KEY"] = ""
            self.assertEqual(credentials.get(CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY"), "saved-synthetic-jev")
            query = security.SecItemCopyMatching.call_args.args[0]
            self.assertTrue(query["kSecAttrAccount"].startswith("capture_filter:compatible:"))
            security.SecItemCopyMatching.return_value = (-25300, None)
            self.assertEqual(credentials.get(CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY"), "")
            self.assertNotIn("synthetic-jev", Settings().model_dump_json())


@unittest.skipUnless(sys.platform == "darwin", "Native controller")
class ControllerBoundaryTests(unittest.TestCase):
    def test_failed_audio_still_requests_help_from_available_context(self):
        from otsc.app import Controller

        for event in ({"type": "audio_flushed", "flush_id": "flush", "complete": False},
                      {"type": "audio_error", "message": "Synthetic audio interruption"}):
            with self.subTest(event=event):
                context = ContextStore()
                context.set_goal("Explain the current design")
                ui = SimpleNamespace(context=context, capture_filter=None, audio=SimpleNamespace(id="audio"),
                                     awaiting_audio_flush="flush", manual_audio_filters=frozenset(),
                                     manual_help_pending=True, pending_manual=True, capture_busy=False,
                                     status=Mock(), relayout=Mock(), flush_context=Mock(), finish_voice_capture=Mock(),
                                     coordinator=SimpleNamespace(request=Mock()))
                ui.send_manual_help_if_ready = lambda: Controller.send_manual_help_if_ready(ui)
                Controller.handle_event(ui, {"capture_id": "audio", **event})
                ui.coordinator.request.assert_called_once_with(manual=True)

    def test_failed_capture_filter_does_not_cancel_manual_help(self):
        from otsc.app import Controller

        context = ContextStore()
        context.set_goal("Explain the current design")
        worker = Mock()
        worker.accept.return_value = True
        worker.pending_ids.return_value = frozenset()
        worker.restoring.return_value = False
        ui = SimpleNamespace(context=context, capture_filter=worker, capture_generation=1,
                             awaiting_audio_flush=None, manual_audio_filters=frozenset({"speech-batch"}),
                             manual_help_pending=True, pending_manual=True, capture_busy=False,
                             status=Mock(), relayout=Mock(), flush_context=Mock(), finish_voice_capture=Mock(),
                             coordinator=SimpleNamespace(request=Mock()), apply_context_event=Mock())
        ui.send_manual_help_if_ready = lambda: Controller.send_manual_help_if_ready(ui)
        job = SimpleNamespace(id="speech-batch", generation=1, session_id=context.session_id, event={"type": "speech"})
        Controller.handle_event(ui, {"type": "capture_filtered", "job": job, "error": "Synthetic filter failure"})
        ui.coordinator.request.assert_called_once_with(manual=True)
        ui.apply_context_event.assert_not_called()

    def test_audio_flush_barrier_excludes_later_speech(self):
        from otsc.app import Controller

        context = ContextStore()
        context.set_goal("Explain")
        worker = Mock()
        worker.pending_ids.return_value = frozenset({"original"})
        worker.restoring.return_value = False
        ui = SimpleNamespace(context=context, capture_filter=worker, audio=SimpleNamespace(id="audio"),
                             awaiting_audio_flush="flush", manual_audio_filters=frozenset(),
                             manual_help_pending=True, pending_manual=True, capture_busy=False,
                             send_manual_help_if_ready=Mock(), flush_context=Mock(), finish_voice_capture=Mock(),
                             coordinator=SimpleNamespace(request=Mock()))
        Controller.handle_event(ui, {"type": "audio_flushed", "capture_id": "audio", "flush_id": "flush", "complete": True})
        self.assertEqual(ui.manual_audio_filters, frozenset({"original"}))
        worker.pending_ids.return_value = frozenset({"original", "later"})
        Controller.send_manual_help_if_ready(ui)
        ui.coordinator.request.assert_not_called()
        worker.pending_ids.return_value = frozenset({"later"})
        Controller.send_manual_help_if_ready(ui)
        ui.coordinator.request.assert_called_once_with(manual=True)

    def test_unchanged_autosave_hashing_is_throttled(self):
        from otsc.app import Controller

        browser = SimpleNamespace(state=SimpleNamespace(model_dump=Mock(return_value={"types": {}})))
        ui = SimpleNamespace(demo=False, settings=SimpleNamespace(local_session_memory=True), checkpoint_at=0,
                             coordinator=SimpleNamespace(current=None), browser=browser,
                             context=SimpleNamespace(session_id="s", revision=1), debug_mode=False, selected_id="",
                             checkpoint_signature=("s", 1, "", digest({"types": {}}), False, ""), session_archive=None)
        with patch("otsc.app.time.monotonic", return_value=10.):
            for _ in range(20):
                Controller.checkpoint_if_enabled(ui)
            browser.state.model_dump.assert_called_once_with()
        with patch("otsc.app.time.monotonic", return_value=12.1):
            Controller.checkpoint_if_enabled(ui)
        self.assertEqual(browser.state.model_dump.call_count, 2)


if __name__ == "__main__":
    unittest.main()
