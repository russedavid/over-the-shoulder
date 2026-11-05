import itertools
import json
import unittest
from unittest.mock import patch

from otsc.context import ContextStore
from otsc.delivery import recover_response
from otsc.planning import WorkProgress
from otsc.quick import QuickProgress
from otsc.scheduler import Cancellation
from otsc.streaming import content_preview


class JsonStreamingTests(unittest.TestCase):
    def setUp(self):
        context = ContextStore()
        context.set_goal("Explain the requested solution")
        self.snapshot = context.snapshot()

    def test_unexpected_layouts_display_before_the_string_or_json_closes(self):
        prefixes = [
            '{"answer":"Use a bounded queue',
            '{"outputs":{"answer":"Use a bounded queue',
            '{"response":{"say":"Use a bounded queue',
            '{"artifacts":{"implementation":{"content":"Use a bounded queue',
            '{"explanation":{"instructions":["Use a bounded queue',
            '[{"text":"Use a bounded queue',
            '```json\n{"answer":"Use a bounded queue',
        ]
        for prefix in prefixes:
            for lane in ("say", "work"):
                with self.subTest(prefix=prefix, lane=lane):
                    messages = []
                    parser = (QuickProgress(messages.append, set(), verbal_only=True) if lane == "say"
                              else WorkProgress(messages.append, self.snapshot))
                    with patch("otsc.planning.time.monotonic", side_effect=itertools.count()):
                        for end in range(1, len(prefix)+1):
                            parser.preview_parser(prefix[:end])
                    if lane == "work":
                        parser.flush()
                        self.assertEqual(json.loads(messages[-1][12:])["content"], "Use a bounded queue")
                    else:
                        self.assertEqual(messages[-1], "Reply draft: Use a bounded queue")
                    self.assertTrue(any("Use" in message for message in messages[:-1]), "Only the final prefix displayed")

    def test_a_json_encoded_response_also_streams_incrementally(self):
        inner = '{"answer":"Use a bounded queue'
        prefix = json.dumps(inner)[:-1]
        messages = []
        stream = QuickProgress(messages.append, set(), verbal_only=True)
        stream.preview_parser(prefix)
        self.assertEqual(messages[-1], "Reply draft: Use a bounded queue")

    def test_internal_metadata_is_not_a_preview(self):
        wire = json.dumps({"decision": {"reason": "INTERNAL", "plan": {"instructions": ["INTERNAL"]}},
                           "summary": "INTERNAL", "reasoning": "INTERNAL", "source_ids": ["INTERNAL"],
                           "artifacts": [{"id": "INTERNAL", "title": "INTERNAL", "annotations": [{"explanation": "INTERNAL"}]}]})
        for prefix in (wire, '```json\n' + wire, json.dumps(wire)):
            messages = []
            QuickProgress(messages.append, set(), verbal_only=True).preview_parser(prefix)
            self.assertEqual(messages, [])
            self.assertIsNone(content_preview(prefix))

    def test_new_layout_preserves_escaped_code_and_unicode(self):
        code = 'def read_count(record):\n    return record["count"]  # 🚀\n'
        prefix = '{"artifacts":{"implementation":{"code":{"content":' + json.dumps(code)[:-1]
        result = content_preview(prefix)
        self.assertEqual(result["content"], code)
        self.assertEqual(result["presentation"], "code")
        self.assertFalse(result["complete"])

    def test_interrupted_new_layout_has_the_same_recoverable_content(self):
        for lane in ("quick", "deep"):
            response = recover_response('{"outputs":{"answer":"Use a bounded queue', self.snapshot,
                                        lane, Cancellation(), lambda text: None)
            content = response.conversation[0].text if lane == "quick" else response.artifacts[0].content
            self.assertEqual(content, "Use a bounded queue")

    def test_explicit_no_change_still_does_not_stream(self):
        messages = []
        QuickProgress(messages.append, set(), verbal_only=True).preview_parser(
            '```json\n{"answer_needed":false,"answer":"Keep the previous answer"}')
        self.assertEqual(messages, [])


if __name__ == "__main__":
    unittest.main()
