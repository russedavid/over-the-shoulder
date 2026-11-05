import asyncio
import json
import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import httpx

from otsc.context import ContextStore
from otsc.planning import CombinedTaskProvider, TypedCombinedAnswer, WorkProgress
from otsc.provider_status import ResponseIncomplete, reset_provider_failures
from otsc.providers import HTTPProvider, event_usage, make_request
from otsc.request_context import Conversation, native_schema
from otsc.scheduler import Cancellation, Cancelled
from otsc.settings import ModelChoice
from tests.test_codex_server import FakeServer
from tests.test_integrations import FakeCredentials
from tests.test_work_streaming import RecordingProgress, example_plan


def context_prompt(snapshot):
    return json.dumps({"context": snapshot.prompt_context(), "section_value_shapes": {"text": "Plain text"}})


class ContextReuseTests(unittest.TestCase):
    def setUp(self):
        self.context = ContextStore()
        self.context.set_goal("Reference information for the current task.")
        self.choice = ModelChoice(provider="codex", model="gpt-6.1-terra", reasoning="low", fast_mode=True)
        self.conversation = Conversation()

    def prepare(self, *, snapshot=None, lane="deep", picture=False):
        snapshot = snapshot or self.context.snapshot()
        return self.conversation.prepare(snapshot, self.choice, lane, "System", {}, context_prompt(snapshot), picture=picture)

    def test_followup_replaces_changed_fields_and_keeps_reference_out_of_delta(self):
        first = self.prepare()
        self.conversation.commit(first, '{"answer":"proposal"}')
        self.context.add("speech", "Change the threshold to 5", "system", "other_people")
        second = self.prepare()
        update = json.loads(second.current)
        self.assertEqual(update["kind"], "update")
        self.assertEqual(first.reference, second.reference)
        self.assertNotIn(self.context.goal, second.current)
        self.assertEqual(update["context_set"]["observations"][-1]["text"], "Change the threshold to 5")
        self.assertEqual(set(update["current_source_ids"]), {o.id for o in self.context.observations})
        self.conversation.commit(second, '{"answer":"updated proposal"}')
        snapshot = self.context.snapshot()
        prompt = json.loads(context_prompt(snapshot))
        prompt["optional_requirement"] = None
        packet = self.conversation.prepare(snapshot, self.choice, "deep", "System", {}, json.dumps(prompt))
        self.assertIn("optional_requirement", json.loads(packet.current)["set"])

    def test_replaced_evidence_filter_changes_and_new_tasks_reset_history(self):
        observation = self.context.add("screen", "value = 1", "screen")
        self.conversation.commit(self.prepare(), "previous")
        observation.text = "value = 2"
        packet = self.prepare()
        self.assertEqual(packet.reset_reason, "source_replaced")
        self.assertEqual(self.conversation.history, [])
        self.conversation.commit(packet, "new")
        filtered = replace(self.context.snapshot(), capture_filter_version="checked-v2")
        self.assertEqual(self.prepare(snapshot=filtered).reset_reason, "task_or_configuration_changed")
        self.context.clear()
        self.assertEqual(self.prepare().reset_reason, "task_or_configuration_changed")

    def test_expired_sources_are_explicitly_ineligible_and_history_is_bounded(self):
        old = self.context.add("speech", "Old question", "system", "other_people")
        self.conversation.commit(self.prepare(), "previous")
        self.context.observations = [o for o in self.context.observations if o.id != old.id]
        packet = self.prepare()
        self.assertNotIn(old.id, json.loads(packet.current)["current_source_ids"])
        with patch("otsc.request_context.MAX_CONVERSATION_TURNS", 1):
            rolled = self.prepare()
        self.assertEqual(rolled.reset_reason, "history_limit")
        self.assertEqual(json.loads(rolled.current)["kind"], "snapshot")

    def test_perception_filters_and_image_requests_are_isolated(self):
        for lane in ("ocr", "screen_filter", "audio_filter", "context_builder", "annotation_repair"):
            self.assertFalse(self.prepare(lane=lane).reusable)
        self.assertFalse(self.prepare(picture=True).reusable)

    def test_codex_retains_a_task_thread_then_starts_fresh_for_a_new_task(self):
        server = FakeServer()
        for _ in range(2):
            snapshot = self.context.snapshot()
            server.generate(self.choice, "deep", Cancellation(), lambda _: None, schema={}, system="System",
                            prompt=context_prompt(snapshot), snapshot=snapshot)
            self.context.add("speech", "A follow-up", "system", "other_people")
        self.assertEqual(sum(r["method"] == "thread/start" for r in server.sent), 1)
        turns = [r["params"] for r in server.sent if r["method"] == "turn/start"]
        self.assertEqual(turns[0]["threadId"], turns[1]["threadId"])
        self.assertNotIn("REFERENCE", turns[1]["input"][0]["text"])
        self.assertIn('"kind": "update"', turns[1]["input"][0]["text"])
        self.context.clear()
        snapshot = self.context.snapshot()
        server.generate(self.choice, "deep", Cancellation(), lambda _: None, schema={}, system="System",
                        prompt=context_prompt(snapshot), snapshot=snapshot)
        self.assertEqual(sum(r["method"] == "thread/start" for r in server.sent), 2)
        self.assertTrue(all(r["params"]["ephemeral"] for r in server.sent if r["method"] == "thread/start"))

    def test_preparation_retains_only_reference_and_never_emits_preview(self):
        server = FakeServer(answer={"answer_needed": False, "response": None})
        progress = RecordingProgress()
        snapshot = self.context.snapshot()
        request = dict(schema={}, system="System", prompt=context_prompt(snapshot), snapshot=snapshot)
        server.generate(self.choice, "quick", Cancellation(), progress, **request, prepare_only=True)
        self.assertEqual(progress.messages, [])
        self.assertEqual(server.conversation.turns, 0)
        self.assertEqual(server.conversation.history, [])
        server.answer = {"answer": "Current assistance"}
        server.generate(self.choice, "quick", Cancellation(), progress, **request)
        turns = [r["params"] for r in server.sent if r["method"] == "turn/start"]
        self.assertEqual(turns[0]["threadId"], turns[1]["threadId"])
        self.assertIn("prepare_context", turns[0]["input"][0]["text"])
        self.assertNotIn("REFERENCE", turns[1]["input"][0]["text"])
        self.assertIn('"kind": "snapshot"', turns[1]["input"][0]["text"])

    def test_real_request_cancels_preparation_instead_of_waiting_for_it(self):
        entered = threading.Event()
        class PreparingServer(FakeServer):
            def _send(self, message):
                if message["method"] == "turn/start":
                    self.hold = "prepare_context" in message["params"]["input"][0]["text"]
                super()._send(message)
                if message["method"] == "turn/start" and self.hold:
                    entered.set()
        server, token, failures = PreparingServer(), Cancellation(), []
        snapshot = self.context.snapshot()
        request = dict(schema={}, system="System", prompt=context_prompt(snapshot), snapshot=snapshot)
        def prepare():
            try:
                server.generate(self.choice, "deep", token, lambda _: None, **request, prepare_only=True)
            except Cancelled:
                failures.append("cancelled")
        thread = threading.Thread(target=prepare)
        thread.start()
        self.assertTrue(entered.wait(1))
        result, _ = server.generate(self.choice, "deep", Cancellation(), lambda _: None, **request)
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, ["cancelled"])
        self.assertEqual(result["summary"], "Keep zero distinct.")


class TypedWorkTests(unittest.TestCase):
    def setUp(self):
        context = ContextStore()
        context.set_goal("Explain the change, then provide code if requested.")
        self.snapshot = context.snapshot()
        self.source = self.snapshot.observations[0].id

    def envelope(self, presentation="code"):
        plan = example_plan(self.source, presentation)
        payload = {"key": "implementation", "source_ids": [self.source], "text": None, "code": None, "image": None, "data_json": None}
        if presentation == "code":
            payload["code"] = {"content": "value = 3\n", "language": "python", "path": "", "basis": "example",
                               "annotations": [{"line": 1, "explanation": "Assign the requested value."}]}
        else:
            payload["text"] = "Use the current value."
        return {"decision": {"answer_needed": True, "answer_reason": "New request", "reuse_previous": False,
                             "reason": "Initial plan", "plan": plan.model_dump()},
                "outputs": [payload], "task": "Change", "summary": "", "conversation": [], "observed_files": [], "open_questions": []}

    def test_native_code_streams_before_annotations_and_trailing_metadata(self):
        wire = json.dumps(self.envelope())
        prefix = wire[:wire.index('"annotations"')]
        progress = RecordingProgress()
        WorkProgress(progress, self.snapshot).preview_parser(prefix)
        preview = json.loads(progress.messages[-1][12:])
        self.assertEqual(preview["content"], "value = 3\n")
        self.assertTrue(preview["complete"])
        self.assertLess(list(TypedCombinedAnswer.model_json_schema()["properties"]).index("outputs"),
                        list(TypedCombinedAnswer.model_json_schema()["properties"]).index("summary"))

    def test_declared_primary_text_is_not_delayed_by_secondary_code(self):
        raw = self.envelope("text")
        code = self.envelope()["outputs"][0]
        code["key"] = "optional_code"
        field = self.envelope()["decision"]["plan"]["outputs"][0]
        field["key"] = "optional_code"
        raw["decision"]["plan"]["outputs"].append(field)
        raw["outputs"].append(code)
        progress = RecordingProgress()
        WorkProgress(progress, self.snapshot).preview_parser(json.dumps(raw))
        self.assertEqual(json.loads(progress.messages[-1][12:])["content"], "Use the current value.")

    def test_known_payload_is_typed_and_invalid_sibling_is_isolated(self):
        raw = self.envelope()
        base = Mock(choice=ModelChoice(provider="codex"), last_raw_text="")
        base.generate_json.return_value = raw
        result = CombinedTaskProvider(base).generate(self.snapshot, "deep", Cancellation(), lambda _: None)
        self.assertEqual(next(a.content for a in result.artifacts if a.kind == "code"), "value = 3\n")
        self.assertEqual(base.generate_json.call_args.kwargs["schema"]["title"], "TypedCombinedAnswer")
        raw["outputs"][0] = {k: v for k, v in raw["outputs"][0].items() if v is not None}
        result = CombinedTaskProvider(base).generate(self.snapshot, "deep", Cancellation(), lambda _: None)
        self.assertEqual(next(a.content for a in result.artifacts if a.kind == "code"), "value = 3\n")
        self.assertFalse(result._delivery_notes)
        raw["outputs"].append({"key": "invalid", "source_ids": [self.source], "code": {"nodes": []}})
        result = CombinedTaskProvider(base).generate(self.snapshot, "deep", Cancellation(), lambda _: None)
        self.assertTrue(any(a.kind == "code" for a in result.artifacts))
        self.assertTrue(result._delivery_notes)


class ProviderStateTests(unittest.TestCase):
    def setUp(self):
        reset_provider_failures()
        self.context = ContextStore()
        self.context.set_goal("Synthetic reference")

    def test_billing_failure_stops_automatic_requests_until_explicit_retry(self):
        calls = []
        def handle(request):
            calls.append(request)
            return httpx.Response(402, json={"error": "Add balance"})
        provider = HTTPProvider(ModelChoice(provider="compatible", model="test", base_url="https://example.test/v1"),
                                FakeCredentials(), transport=httpx.MockTransport(handle))
        request = dict(schema={}, system="System", prompt="Question")
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                provider.generate_json(self.context.snapshot(), "deep", Cancellation(), lambda _: None, **request)
        self.assertEqual(len(calls), 1)
        reset_provider_failures()
        with self.assertRaises(RuntimeError):
            provider.generate_json(self.context.snapshot(), "deep", Cancellation(), lambda _: None, **request)
        self.assertEqual(len(calls), 2)

    def test_real_http_request_interrupts_preparation_waiting_for_network_data(self):
        entered, closed = threading.Event(), threading.Event()
        requests, outcome = [], []
        class WaitingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                entered.set()
                await asyncio.Future()
                yield b""
            async def aclose(self):
                closed.set()
        def handle(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(200, stream=WaitingStream())
            event = {"choices": [{"delta": {"content": '{"answer":"fresh"}'}, "finish_reason": "stop"}]}
            return httpx.Response(200, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")
        provider = HTTPProvider(ModelChoice(provider="compatible", model="anthropic/claude-opus-5-5",
                                base_url="https://api.deepinfra.com/v1/openai"), FakeCredentials(), transport=httpx.MockTransport(handle))
        snapshot, token = self.context.snapshot(), Cancellation()
        request = dict(schema={}, system="System", prompt=context_prompt(snapshot))
        def prepare():
            try:
                provider.prepare_context(snapshot, "deep", token, lambda _: None, **request)
            except Cancelled:
                outcome.append("cancelled")
        thread = threading.Thread(target=prepare, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))
        response = provider.generate_json(snapshot, "deep", Cancellation(), lambda _: None, **request)
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(closed.is_set())
        self.assertEqual(outcome, ["cancelled"])
        self.assertEqual(response, {"answer": "fresh"})

    def test_final_truncated_chunk_is_preserved_before_reporting_limit(self):
        def handle(request):
            event = {"choices": [{"delta": {"content": '{"content":"complete code"}'}, "finish_reason": "length"}]}
            return httpx.Response(200, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")
        provider = HTTPProvider(ModelChoice(provider="compatible", model="test", base_url="https://example.test/v1"),
                                FakeCredentials(), transport=httpx.MockTransport(handle))
        with self.assertRaises(ResponseIncomplete):
            provider.generate_json(self.context.snapshot(), "deep", Cancellation(), lambda _: None,
                                   schema={}, system="System", prompt="Question")
        self.assertEqual(provider.last_raw_text, '{"content":"complete code"}')

    def test_native_anthropic_schema_and_stable_cache_block_are_used(self):
        choice = ModelChoice(provider="anthropic", model="claude-opus-5-5", reasoning="low")
        snapshot = self.context.snapshot()
        packet = Conversation().prepare(snapshot, choice, "deep", "System", {}, context_prompt(snapshot))
        _, _, body = make_request(choice, "", "synthetic", packet=packet, schema=TypedCombinedAnswer.model_json_schema())
        self.assertNotIn("tool_choice", body)
        self.assertEqual(body["output_config"]["effort"], "low")
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertIn("cache_control", body["messages"][0]["content"][0])
        adapted = native_schema({"type": "object", "properties": {"minimum": {"type": "integer", "minimum": 0}},
                                 "required": ["minimum"], "default": {"minimum": 1}})
        self.assertIn("minimum", adapted["properties"])
        self.assertIn("minimum", adapted["properties"]["minimum"]["description"])
        self.assertEqual(adapted["default"], {"minimum": 1})

    def test_native_http_followup_preserves_signed_blocks_and_repair_is_isolated(self):
        bodies = []
        def handle(request):
            bodies.append(json.loads(request.content))
            events = [
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Opaque synthetic block"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "opaque-signature"}},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": '{"answer":"current proposal"}'}},
                {"type": "message_stop"},
            ]
            return httpx.Response(200, text="".join("data: " + json.dumps(event) + "\n\n" for event in events))
        provider = HTTPProvider(ModelChoice(provider="anthropic", model="claude-opus-5-5", reasoning="low"),
                                FakeCredentials(), transport=httpx.MockTransport(handle))
        for lane, schema in (("deep", {}), ("deep", {"title": "AnnotationRepair"}), ("deep", {})):
            snapshot = self.context.snapshot()
            provider.generate_json(snapshot, lane, Cancellation(), lambda _: None, schema=schema,
                                   system="System", prompt=context_prompt(snapshot))
            self.context.add("speech", "The new value is 5", "system", "other_people")
        self.assertEqual(len(bodies[1]["messages"]), 2)
        self.assertEqual(len(bodies[2]["messages"]), 4)
        assistant = bodies[2]["messages"][2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"][0]["signature"], "opaque-signature")
        current = bodies[2]["messages"][-1]["content"][0]["text"]
        self.assertIn('"kind": "update"', current)
        self.assertNotIn("Synthetic reference", current)
        self.assertEqual(event_usage("openai", {"usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 80}}})["input_tokens"], 100)
        self.assertEqual(event_usage("anthropic", {"usage": {"input_tokens": 20, "cache_read_input_tokens": 80}})["input_tokens"], 100)

    def test_deepinfra_preparation_and_followups_share_schema_reference_and_context(self):
        requests = []
        def handle(request):
            body = json.loads(request.content)
            requests.append(body)
            preparing = "prepare_context" in body["messages"][-1]["content"]
            answer = {"answer_needed": False, "response": None} if preparing else {"answer": "current proposal"}
            event = {"choices": [{"delta": {"content": json.dumps(answer)}, "finish_reason": "stop"}]}
            return httpx.Response(200, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")
        provider = HTTPProvider(ModelChoice(provider="compatible", model="anthropic/claude-opus-5-5", reasoning="low",
                                base_url="https://api.deepinfra.com/v1/openai", max_tokens=12000),
                                FakeCredentials(), transport=httpx.MockTransport(handle))
        snapshot = self.context.snapshot()
        provider.prepare_context(snapshot, "deep", Cancellation(), lambda _: None,
                                 schema={}, system="System", prompt=context_prompt(snapshot))
        self.assertEqual(provider.context_for("deep").conversation.history, [])
        for _ in range(2):
            snapshot = self.context.snapshot()
            provider.generate_json(snapshot, "deep", Cancellation(), lambda _: None,
                                   schema={}, system="System", prompt=context_prompt(snapshot))
            self.context.add("speech", "Use the newest requirement", "system", "other_people")
        self.assertEqual(requests[0]["response_format"], requests[2]["response_format"])
        self.assertEqual(requests[0]["response_format"]["type"], "json_schema")
        self.assertEqual(requests[0]["prompt_cache_key"], requests[2]["prompt_cache_key"])
        self.assertEqual(requests[0]["messages"][:2], requests[2]["messages"][:2])
        self.assertIn("RESPONSE SCHEMA", requests[2]["messages"][0]["content"])
        self.assertEqual(requests[2]["messages"][1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(requests[2]["messages"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(len(requests[2]["messages"]), 5)
        self.assertIn('"kind": "update"', requests[2]["messages"][-1]["content"])
        self.assertEqual(requests[2]["max_tokens"], 12000)
        self.assertEqual(requests[2]["reasoning_effort"], "low")


if __name__ == "__main__":
    unittest.main()
