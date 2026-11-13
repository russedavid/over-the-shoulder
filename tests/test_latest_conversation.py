import json
import unittest
from dataclasses import replace

from otsc.context import ContextStore
from otsc.models import NoAnswerUpdate
from otsc.quick import QuickProgress, QuickProvider, spoken_text
from otsc.scheduler import Cancellation
from otsc.settings import ModelChoice


class RequestRecorder:
    choice = ModelChoice(provider="codex", model="synthetic")

    def generate_json(self, snapshot, lane, token, progress, **request):
        self.request = json.loads(request["prompt"])
        return {"answer_needed": False, "source_ids": [], "response": None, "reason": "Synthetic request inspection."}


class LatestConversationTests(unittest.TestCase):
    def test_say_keeps_dialogue_across_screen_refreshes_and_more_than_twelve_turns(self):
        context = ContextStore(clock=lambda: 1000)
        context.set_goal("Discuss the design")
        question = context.add("speech", "Who owns approval?", "system", "other_people", at=750)
        for n in range(25):
            context.add("speech", f"Detail {n}", "microphone", "primary_user", at=800+n)
            context.add("screen", f"Editor frame {n}", "screen", at=850+n)
        recorder = RequestRecorder()
        QuickProvider(recorder, verbal_only=True).generate(context.snapshot(), "quick", Cancellation(), lambda _: None)
        rows = recorder.request["observations"]
        self.assertEqual(sum(r["kind"]=="speech" for r in rows), 26)
        self.assertEqual(sum(r["kind"]=="screen" for r in rows), 3)
        self.assertIn(question.id, [r["id"] for r in rows])

    def test_new_question_remains_focus_with_large_goal_and_old_reply(self):
        context = ContextStore(clock=lambda: 1000)
        context.set_goal("Background reference. " * 1000)
        older = context.add("speech", "How is initialization performed?", "system", "other_people", at=990)
        current = context.add("speech", "Now explain how buffer reuse is synchronized.", "system", "other_people", at=1000)
        snapshot = replace(context.snapshot(), previous_quick_answer=json.dumps({
            "conversation": [{"source_id": older.id, "text": "Prior initialization explanation."}]}))
        recorder = RequestRecorder()
        result = QuickProvider(recorder, verbal_only=True).generate(snapshot, "quick", Cancellation(), lambda text: None)
        self.assertIsInstance(result, NoAnswerUpdate)
        focus = recorder.request["latest_conversation_turn"]
        self.assertEqual(focus["id"], current.id)
        self.assertEqual(focus["speaker"], "other_people")
        self.assertIn("buffer reuse", focus["text"])
        self.assertEqual(recorder.request["previous_suggested_reply_sources"], [older.id])

    def test_typed_participant_note_can_be_the_current_turn(self):
        context = ContextStore(clock=lambda: 1000)
        context.set_goal("Help with a design discussion.")
        context.add("speech", "Prior question", "system", "other_people", at=990)
        current = context.add("note", "Use a bounded queue instead.", "typed", "primary_user", at=1000)
        recorder = RequestRecorder()
        QuickProvider(recorder, verbal_only=True).generate(context.snapshot(), "quick", Cancellation(), lambda text: None)
        self.assertEqual(recorder.request["latest_conversation_turn"]["id"], current.id)
        self.assertEqual(recorder.request["latest_conversation_turn"]["speaker"], "primary_user")

    def test_spoken_prose_survives_complete_and_partial_code_blocks(self):
        examples = [
            ("Use a bounds mask.\n```python\nresult = input_buffer + 1\n```\nThen check the tail.", "Use a bounds mask.\nThen check the tail."),
            ("Use a bounds mask.\n```python\nresult = input_buffer", "Use a bounds mask."),
            ("Keep `input_buffer` unchanged.\n~~~python\ninput_buffer.clear()\n~~~", "Keep `input_buffer` unchanged."),
        ]
        for original, expected in examples:
            with self.subTest(original=original):
                self.assertEqual(spoken_text(original), expected)

    def test_unexpected_fenced_text_remains_visible_in_the_received_reply(self):
        messages = []
        progress = QuickProgress(messages.append, {"question"}, verbal_only=True)
        response = {"answer_needed": True, "source_ids": ["question"], "response": {
            "conversation": [{"source_id": "question", "text": "I will mask the last block.\n```python\nunsafe_to_read_aloud = 1\n```"}]}}
        encoded = json.dumps(response)
        for length in range(1, len(encoded) + 1):
            progress.preview_parser(encoded[:length])
        self.assertTrue(any("mask the last block" in message for message in messages))
        self.assertTrue(any("unsafe_to_read_aloud" in message for message in messages))

    def test_verbal_code_does_not_replace_independent_work(self):
        context = ContextStore()
        context.set_goal("Implement the requested function.")
        source = context.add("speech", "Now write the function.", "system", "other_people")

        class CodeOnlyProvider:
            choice = ModelChoice()

            def generate_json(self, *arguments, **keywords):
                return {"answer_needed": True, "source_ids": [source.id], "reason": "New coding request.",
                        "response": {"task": "Implement function", "summary": "", "open_questions": [],
                                     "conversation": [{"source_id": source.id, "action": "answer", "artifact_effect": "none",
                                                       "text": "```python\ndef count_items(items):\n    return len(items)\n```"}]}}

        result = QuickProvider(CodeOnlyProvider(), verbal_only=True).generate(
            context.snapshot(), "quick", Cancellation(), lambda message: None)
        self.assertIn("def count_items", result.conversation[0].text)
        self.assertEqual(result.artifacts, [])

    def test_background_goal_citation_survives_the_recent_observation_limit(self):
        current_time = [0.0]
        context = ContextStore(clock=lambda: current_time[0])
        context.set_goal("Verified background reference. " * 600)
        goal_source = context.observations[0]
        current_time[0] = 1000
        for index in range(13):
            current = context.add("speech", f"Question number {index}", "system", "other_people", at=987 + index)

        class CitedReplyProvider:
            choice = ModelChoice()
            background_source = goal_source.id
            reply_source = current.id

            def generate_json(self, *arguments, **request):
                self.request = json.loads(request["prompt"])
                return {"answer_needed": True, "source_ids": [self.background_source, current.id],
                        "reason": "The current question uses the supplied background.",
                        "response": {"task": "Answer the current question", "summary": "", "open_questions": [],
                                     "conversation": [{"source_id": self.reply_source, "action": "answer",
                                                       "artifact_effect": "none", "text": "The supplied reference supports this answer."}]}}

        provider = CitedReplyProvider()
        assistant = QuickProvider(provider, verbal_only=True)
        result = assistant.generate(context.snapshot(), "quick", Cancellation(), lambda message: None)
        self.assertEqual(result.conversation[0].source_id, current.id)
        self.assertNotIn(goal_source.id, {item["id"] for item in provider.request["observations"]})
        self.assertEqual(provider.request["goal_sources"], [{"id": goal_source.id, "field": "goal",
                                                            "prefix_characters": len(goal_source.text)}])

        provider.background_source = "invented-source"
        result = assistant.generate(context.snapshot(), "quick", Cancellation(), lambda message: None)
        self.assertEqual(result.conversation[0].text, "The supplied reference supports this answer.")

        provider.background_source = goal_source.id
        provider.reply_source = goal_source.id
        result = assistant.generate(context.snapshot(), "quick", Cancellation(), lambda message: None)
        self.assertEqual(result.conversation[0].text, "The supplied reference supports this answer.")

        provider.reply_source = current.id
        context.set_goal("The old reference has been replaced.")
        result = assistant.generate(context.snapshot(), "quick", Cancellation(), lambda message: None)
        self.assertEqual(result.conversation[0].text, "The supplied reference supports this answer.")


if __name__ == "__main__":
    unittest.main()
