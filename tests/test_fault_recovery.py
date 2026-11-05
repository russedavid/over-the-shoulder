import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from evals.fault_injection import fixture
from otsc.context import ContextStore
from otsc.delivery import prepare_response
from otsc.images import image_path
from otsc.models import Artifact
from otsc.output_categories import CategoryBrowser
from otsc.output_history import OutputHistory
from otsc.parallel_assistance import VisualProvider, WorkProvider
from otsc.planning import CombinedTaskProvider
from otsc.provider_status import ResponseIncomplete
from otsc.providers import HTTPProvider
from otsc.quick import QuickProvider
from otsc.scheduler import Cancellation
from otsc.session_archive import SessionArchive
from otsc.settings import ModelChoice


class FaultRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.context = ContextStore()
        self.context.set_goal("Synthetic queue discussion")
        self.snapshot = self.context.snapshot()

    def base(self, raw):
        return SimpleNamespace(choice=ModelChoice(), last_raw_text="", generate_json=lambda *args, **kwargs: raw)

    def test_equal_capture_timestamps_keep_the_newest_question_last(self):
        context = ContextStore(clock=lambda: 1000)
        context.set_goal("Synthetic ordering probe")
        older = context.add("speech", "Old question", "system", "other_people", at=1000)
        older.id = "z-older"
        newer = context.add("speech", "New question", "system", "other_people", at=1000)
        newer.id = "a-newer"
        self.assertEqual(context.snapshot().observations[-1].text, "New question")

    def test_invalid_unicode_does_not_crash_history_or_lose_valid_emoji(self):
        raw = fixture(self.context)
        raw["conversation"][0]["text"] = "Keep \ud800 the queue bounded. 🚀"
        raw["artifacts"][0]["content"] += "# malformed: \udfff; paired: \ud83d\ude80\n"
        response = prepare_response(raw, self.snapshot, "deep", Cancellation(), lambda text: None)
        self.assertIn("Keep \ufffd the queue bounded. 🚀", response.model_dump_json())
        self.assertIn("paired: 🚀", response.artifacts[0].content)
        history = OutputHistory()
        entry = history.append(response, session_id=self.context.session_id, goal=self.context.goal, lane="deep")
        browser = CategoryBrowser()
        browser.ingest(entry)
        browser.state.model_dump_json()

    def test_say_recovers_scalar_and_unexpected_named_output(self):
        for raw, text in ((42, "42"), ({"outputs": {"answer": "Keep the queue bounded."}}, "Keep the queue bounded.")):
            with self.subTest(raw=raw):
                response = QuickProvider(self.base(raw), verbal_only=True).generate(self.snapshot, "quick", Cancellation(), lambda text: None)
                self.assertEqual(response.conversation[0].text, text)

    def test_work_recovers_artifact_map_without_a_plan(self):
        raw = {"artifacts": {"implementation": fixture(self.context)["artifacts"][0]}}
        response = WorkProvider(CombinedTaskProvider(self.base(raw))).generate(self.snapshot, "deep", Cancellation(), lambda text: None)
        self.assertEqual(response.artifacts[0].content, raw["artifacts"]["implementation"]["content"])

    def test_unrendered_visual_keep_uses_the_available_brief(self):
        raw = {"needed": True, "visual": {"action": "keep", "prompt": "Draw a producer, bounded queue, and consumer."}}
        response = VisualProvider(self.base(raw)).generate(self.snapshot, "visual", Cancellation(), lambda text: None)
        self.assertEqual(json.loads(response.artifacts[0].content)["action"], "generate")

    def test_last_received_code_is_flushed_before_a_connection_error(self):
        messages = []

        def generate(snapshot, lane, token, progress, **request):
            prefix = '{"outputs":[{"key":"implementation","code":{"content":"'
            progress.preview_parser(prefix + "event_count_")
            progress.preview_parser(prefix + "event_count_0 = 17\\nevent_count_1 = 18\\n")
            raise ResponseIncomplete("Synthetic interrupted read")

        base = self.base(None)
        base.generate_json = generate
        with patch("otsc.planning.time.monotonic", return_value=1.0):
            with self.assertRaises(ResponseIncomplete):
                WorkProvider(CombinedTaskProvider(base)).generate(self.snapshot, "deep", Cancellation(), messages.append)
        self.assertEqual(json.loads(messages[-1][12:])["content"], "event_count_0 = 17\nevent_count_1 = 18\n")

    def test_invalid_image_descriptor_has_a_readable_fallback(self):
        for identifier in (None, [], {}, 123):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                image_path({"asset_id": identifier, "sha256": "0" * 64})
        artifact = Artifact(id="image", title="Image", kind="image", content='{"status":{},"caption":"Queue layout"}',
                            language="", path="", basis="discussion", source_ids=[], annotations=[], nodes=[], edges=[])
        self.assertIn("Queue layout", artifact.annotated_text())

    def test_bad_archive_record_cannot_break_later_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = SessionArchive(directory)
            archive.record(self.context.session_id, "broken", {"unsupported": object()})
            self.assertTrue(archive.error)
            archive.record(self.context.session_id, "partial_output", {"content": "Received \ud800 text"})
            archive.record(self.context.session_id, "output", {"content": "Next answer"})
            archive.close()
            rows = [json.loads(line) for line in next(Path(directory).glob("*.jsonl")).read_text().splitlines()]
            self.assertEqual([row["event"] for row in rows], ["partial_output", "output"])
            self.assertEqual(rows[-1]["data"]["content"], "Next answer")

    def test_malformed_anthropic_block_cannot_truncate_retained_turn(self):
        wire = '{"answer":"Keep all of this answer for follow-up questions."}'

        def handle(request):
            events = [
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": wire[:20]}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": None}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": wire[20:]}},
                {"type": "message_stop"},
            ]
            return httpx.Response(200, text="".join("data: " + json.dumps(event) + "\n\n" for event in events))

        provider = HTTPProvider(ModelChoice(provider="anthropic", model="claude-sonnet-4-5"),
                                SimpleNamespace(get=lambda *args: "synthetic-local-credential"),
                                transport=httpx.MockTransport(handle))
        provider.generate_json(self.snapshot, "quick", Cancellation(), lambda text: None,
                               schema={"type": "object"}, system="Use supplied context.",
                               prompt=json.dumps(self.snapshot.prompt_context()))
        retained = provider.context_for("quick").conversation.history[-1][1]
        text = "".join(block.get("text", "") for block in retained) if isinstance(retained, list) else retained
        self.assertEqual(text, wire)


if __name__ == "__main__":
    unittest.main()
