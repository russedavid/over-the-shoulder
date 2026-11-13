import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from otsc.context import ContextStore
from otsc.delivery import prepare_response
from otsc.parallel_assistance import WorkProvider
from otsc.planning import CombinedTaskProvider, WorkProgress
from otsc.provider_status import ResponseIncomplete
from otsc.quick import QuickProvider
from otsc.scheduler import Cancellation
from otsc.settings import ModelChoice
from tests.test_work_streaming import RecordingProgress, example_plan


class FailForwardTests(unittest.TestCase):
    def setUp(self):
        self.context = ContextStore(clock=lambda: 1000)
        self.context.set_goal("Explain the current task and provide the requested code.")
        self.question = self.context.add("speech", "How does buffer reuse work?", "system", "other_people", at=980)
        for number in range(15):
            self.context.add("screen", f"View {number}", "screen", at=985 + number)
        self.snapshot = self.context.snapshot()

    def provider(self, response):
        return SimpleNamespace(choice=ModelChoice(), last_raw_text="", generate_json=Mock(return_value=response))

    def test_old_question_and_malformed_references_never_delay_say(self):
        # The old question is still in the shared snapshot but outside Say's expanded text allowance.
        for number in range(8):
            self.context.add("speech", f"Subsequent discussion {number}. " + "detail " * 1200,
                             "system", "other_people", at=990 + number)
        self.snapshot = self.context.snapshot()
        for reference in (self.question.id, "stale-id", None, [], {"id": "wrong-shape"}):
            with self.subTest(reference=reference):
                # Put text before bookkeeping, as a provider is permitted to do.
                response = {"response": {"conversation": [{"text": "Reuse the buffer only after completion.",
                                                            "source_id": reference}]},
                            "answer_needed": True, "source_ids": [reference]}
                messages, requests = [], []

                def generate(snapshot, lane, token, progress, **request):
                    requests.append(json.loads(request["prompt"]))
                    wire = json.dumps(response)
                    cutoff = wire.index('"source_id"')
                    progress.preview_parser(wire[:cutoff])
                    self.assertEqual(messages[-1], "Reply draft: Reuse the buffer only after completion.")
                    return response

                base = self.provider(response)
                base.generate_json.side_effect = generate
                result = QuickProvider(base, verbal_only=True).generate(self.snapshot, "quick", Cancellation(), messages.append)
                self.assertEqual(result.conversation[0].text, "Reuse the buffer only after completion.")
                self.assertNotIn(self.question.id, {item["id"] for item in requests[0]["observations"]})
                self.assertEqual(base.generate_json.call_count, 1)

    def test_work_streams_before_plan_and_source_fields_exist(self):
        progress = RecordingProgress()
        stream = WorkProgress(progress, self.snapshot)
        stream.preview_parser('{"outputs":[{"key":"implementation","code":{"content":"def release_buffer(buffer):\\n')
        data = json.loads(progress.messages[-1][12:])
        self.assertEqual(data["content"], "def release_buffer(buffer):\n")
        self.assertEqual(data["presentation"], "code")
        self.assertFalse(data["complete"])

    def test_invalid_plan_duplicate_keys_and_payload_metadata_preserve_every_output(self):
        code = "def release_buffer(buffer):\n    buffer.release()\n"
        raw = {"decision": {"plan": {"unexpected": True}}, "outputs": [
            {"key": "answer", "text": "Wait for completion before releasing the allocation.", "source_ids": None},
            {"key": "answer", "code": {"content": code, "annotations": [], "basis": "unrecognized"}},
            {"key": "measurements", "data_json": "{unfinished data"},
        ]}
        base = self.provider(raw)
        result = WorkProvider(CombinedTaskProvider(base)).generate(self.snapshot, "deep", Cancellation(), lambda text: None)
        self.assertEqual([a.content for a in result.artifacts], [raw["outputs"][0]["text"], code, "{unfinished data"])
        self.assertEqual(len({a.id for a in result.artifacts}), 3)
        self.assertEqual(base.generate_json.call_count, 1)
        self.assertFalse(any(note.get("message") for note in result._delivery_notes))

    def test_payload_that_disagrees_with_valid_plan_is_still_readable(self):
        plan = example_plan(self.question.id)
        raw = {"decision": {"answer_needed": True, "answer_reason": "A new question.", "reuse_previous": False,
                            "reason": "Answer now.", "plan": plan.model_dump()},
               "task": "Explain reuse", "summary": "", "conversation": [], "observed_files": [], "open_questions": [],
               "outputs": [{"key": "implementation", "source_ids": [self.question.id],
                            "text": "The allocation must outlive outstanding work.", "code": None, "image": None, "data_json": None}]}
        base = self.provider(raw)
        result = WorkProvider(CombinedTaskProvider(base)).generate(self.snapshot, "deep", Cancellation(), lambda text: None)
        self.assertEqual(result.artifacts[0].content, raw["outputs"][0]["text"])
        self.assertEqual(result._task_plan, plan.model_dump())
        self.assertEqual(base.generate_json.call_count, 1)

    def test_parse_failure_recovers_reply_text_without_retry(self):
        messages = []
        base = self.provider(None)
        reply = "Wait for the completion signal before reusing the buffer. " * 80

        def generate(snapshot, lane, token, progress, **request):
            progress.preview_parser('{"response":{"conversation":[{"text":' + json.dumps(reply) + '}],"bad":')
            raise ValueError("Malformed final JSON")

        base.generate_json.side_effect = generate
        response = QuickProvider(base, verbal_only=True).generate(self.snapshot, "quick", Cancellation(), messages.append)
        self.assertEqual(response.conversation[0].text, reply)
        self.assertEqual(messages[-1], "Reply draft: " + reply)
        self.assertEqual(base.generate_json.call_count, 1)

    def test_interrupted_transport_keeps_draft_out_of_completed_history(self):
        for lane in ("quick", "deep"):
            with self.subTest(lane=lane):
                messages = []
                base = self.provider(None)

                def generate(snapshot, lane, token, progress, **request):
                    wire = ('{"response":{"conversation":[{"text":"Reuse requires' if lane == "quick" else
                            '{"outputs":[{"key":"implementation","code":{"content":"def release_buffer(')
                    base.last_raw_text = wire
                    progress.preview_parser(wire)
                    raise ResponseIncomplete("Synthetic connection interruption")

                base.generate_json.side_effect = generate
                provider = QuickProvider(base, verbal_only=True) if lane == "quick" else WorkProvider(CombinedTaskProvider(base))
                with self.assertRaises(ResponseIncomplete):
                    provider.generate(self.snapshot, lane, Cancellation(), messages.append)
                self.assertTrue(messages)
                self.assertEqual(base.generate_json.call_count, 1)

    def test_failed_new_request_cannot_recover_previous_reply(self):
        for lane in ("quick", "deep"):
            with self.subTest(lane=lane):
                base = self.provider(None)
                base.last_raw_text = '{"answer":"OLD RESPONSE MUST NOT REAPPEAR"}'
                base.generate_json.side_effect = ValueError("No new response")
                provider = QuickProvider(base, verbal_only=True) if lane == "quick" else WorkProvider(CombinedTaskProvider(base))
                with self.assertRaises(ValueError):
                    provider.generate(self.snapshot, lane, Cancellation(), lambda text: None)
                self.assertEqual(base.last_raw_text, "")

    def test_invalid_patch_stays_visible_without_an_invented_baseline(self):
        patch = "--- a/unknown.py\n+++ b/unknown.py\n@@ invalid hunk @@\n+return count\n"
        raw = {"artifacts": [{"id": "change", "kind": "patch", "content": patch, "path": "unknown.py",
                              "basis": "verified_file", "source_ids": ["unknown"]}]}
        response = prepare_response(raw, self.snapshot, "deep", Cancellation(), lambda text: None)
        self.assertEqual(response.artifacts[0].content, patch)
        self.assertEqual(response.artifacts[0].kind, "code")
        self.assertIsNone(response.artifacts[0].diff_context)
        self.assertEqual(response.observed_files, [])


if __name__ == "__main__":
    unittest.main()
