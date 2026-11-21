import itertools
import json
import unittest
from unittest.mock import patch

from otsc.context import ContextStore
from otsc.planning import TaskPlan, WorkProgress


def example_plan(source, presentation="code"):
    return TaskPlan(task="Produce the requested work", approach="Produce one concise deliverable.",
                    instructions=["Keep the requested interface."], outputs=[{
                        "key": "implementation", "label": "Implementation", "purpose": "Solve the current task.",
                        "instructions": "Provide the requested work.", "presentation": presentation, "data_schema": "",
                    }], assumptions=[], quality_checks=["Respect the input contract."], source_ids=[source])


class RecordingProgress:
    def __init__(self):
        self.messages, self.events = [], []

    def __call__(self, message):
        self.messages.append(message)

    def record(self, event, **fields):
        self.events.append((event, fields))


class WorkStreamingTests(unittest.TestCase):
    def setUp(self):
        context = ContextStore()
        context.set_goal("Implement the requested function.")
        self.snapshot = context.snapshot()
        self.source = self.snapshot.observations[0].id
        self.plan = example_plan(self.source)

    def envelope(self, content, *, sources=None, answer_needed=True, presentation="code"):
        plan = example_plan(self.source, presentation)
        value = json.dumps({"content": content, "language": "python", "path": "", "basis": "example",
                            "annotations": [{"line": 1, "explanation": "Explain the source."}]}, ensure_ascii=True) if presentation == "code" else content
        return json.dumps({"decision": {"answer_needed": answer_needed, "answer_reason": "INTERNAL PLAN REASON",
                                        "reuse_previous": False, "reason": "INTERNAL REVIEW", "plan": plan.model_dump()},
                           "task": "Implement a function", "summary": "DO NOT SHOW SUMMARY", "conversation": [],
                           "outputs": [{"key": "implementation", "source_ids": sources or [self.source], "value_json": value}],
                           "observed_files": [], "open_questions": []})

    def test_combined_code_is_visible_before_annotations_or_envelope_finish(self):
        content = 'def increment_count(count):\n    return count + 1\n'
        wire = self.envelope(content)
        incomplete = wire[:wire.index('annotations') - 2]
        progress = RecordingProgress()
        stream = WorkProgress(progress, self.snapshot)
        with patch("otsc.planning.time.monotonic", side_effect=itertools.count()):
            for size in range(1, len(incomplete) + 1):
                self.assertEqual(stream.preview_parser(incomplete[:size]), "")
        previews = [json.loads(message[12:]) for message in progress.messages]
        self.assertTrue(previews)
        self.assertEqual(previews[-1]["content"], content)
        self.assertTrue(previews[-1]["complete"])
        self.assertTrue(any(not preview["complete"] for preview in previews))
        self.assertFalse(any("INTERNAL" in message or "DO NOT SHOW" in message for message in progress.messages))
        self.assertEqual([event for event, _ in progress.events].count("work_content_complete"), 1)

    def test_long_content_and_nested_escapes_are_not_truncated(self):
        content = 'label = "quotation \\" and a snowman ☃ 😀"\n' + "result_count = 1\n" * 150
        progress = RecordingProgress()
        WorkProgress(progress, self.snapshot).preview_parser(self.envelope(content))
        self.assertEqual(json.loads(progress.messages[-1][12:])["content"], content)
        self.assertGreater(len(content), 1000)

    def test_no_change_suppresses_output_but_unknown_sources_do_not(self):
        for wire in [self.envelope("private draft", answer_needed=False), self.envelope("private draft", sources=["invented-source"])]:
            progress = RecordingProgress()
            stream = WorkProgress(progress, self.snapshot)
            stream.preview_parser(wire)
            if json.loads(wire)["decision"]["answer_needed"]:
                self.assertEqual(json.loads(progress.messages[-1][12:])["content"], "private draft")
            else:
                self.assertEqual(progress.messages, [])

    def test_text_and_arbitrary_json_values_can_stream(self):
        for presentation, content in [("text", "First useful explanation.\nMore follows."), ("json", '{"new_specification": [1, 2, 3]}')]:
            progress = RecordingProgress()
            stream = WorkProgress(progress, self.snapshot)
            stream.preview_parser(self.envelope(content, presentation=presentation))
            self.assertEqual(json.loads(progress.messages[-1][12:])["content"], content)

    def test_separate_planner_path_also_streams_code_before_annotations(self):
        progress = RecordingProgress()
        stream = WorkProgress(progress, self.snapshot, self.plan)
        wire = '{"outputs":{"implementation":{"content":"def increment_count(count):\\n    return count + 1\\n",'
        stream.preview_parser(wire)
        self.assertEqual(json.loads(progress.messages[-1][12:])["content"], "def increment_count(count):\n    return count + 1\n")

    def test_multi_section_text_streams_all_sections_progressively(self):
        plan = TaskPlan(
            task="Design system", approach="Cover scope and architecture.",
            instructions=["Be concise."],
            outputs=[
                {"key": "scope", "label": "Scope", "purpose": "Set scope.", "instructions": "Short.", "presentation": "text", "data_schema": ""},
                {"key": "arch", "label": "Architecture", "purpose": "Map services.", "instructions": "Short.", "presentation": "text", "data_schema": ""},
            ],
            assumptions=[], quality_checks=["Stay grounded."], source_ids=[self.source],
        )
        wire = json.dumps({
            "decision": {"answer_needed": True, "answer_reason": "Design", "reuse_previous": False, "reason": "New", "plan": plan.model_dump()},
            "outputs": [
                {"key": "scope", "source_ids": [self.source], "text": "Pilot read-only drafting.", "code": None, "image": None, "data_json": None},
                {"key": "arch", "source_ids": [self.source], "text": "Cloud Run + Firestore.", "code": None, "image": None, "data_json": None},
            ],
            "task": "Design", "summary": "", "conversation": [], "observed_files": [], "open_questions": [],
        })
        partial = wire[:wire.index("Firestore")]
        progress = RecordingProgress()
        stream = WorkProgress(progress, self.snapshot)
        with patch("otsc.planning.time.monotonic", side_effect=itertools.count()):
            stream.preview_parser(partial)
            stream.preview_parser(wire)
        previews = [json.loads(m[12:]) for m in progress.messages]
        self.assertIn("Architecture\nCloud Run + ", previews[0]["content"])
        self.assertFalse(previews[0]["complete"])
        self.assertIn("Architecture\nCloud Run + Firestore.", previews[-1]["content"])
        self.assertTrue(previews[-1]["complete"])

    def test_completed_code_counts_streaming_annotations_incrementally(self):
        wire = json.dumps({
            "decision": {"answer_needed": True, "answer_reason": "Code", "reuse_previous": False, "reason": "New", "plan": self.plan.model_dump()},
            "outputs": [{
                "key": "implementation", "source_ids": [self.source], "text": None, "image": None, "data_json": None,
                "code": {"content": "x = 1\ny = 2\n", "language": "python", "path": "a.py", "basis": "observed_fragment",
                         "annotations": [{"line": 1, "explanation": "Init x."}, {"line": 2, "explanation": "Init y."}]},
            }],
            "task": "Code", "summary": "", "conversation": [], "observed_files": [], "open_questions": [],
        })
        after_content = wire[:wire.index('"language"')]
        before_anns = wire[:wire.index('"annotations"')]
        split_line_key = wire[:wire.index('"line"') + 4]
        progress = RecordingProgress()
        stream = WorkProgress(progress, self.snapshot)
        with patch("otsc.planning.time.monotonic", side_effect=itertools.count()):
            stream.preview_parser(after_content)
            stream.preview_parser(before_anns)
            stream.preview_parser(split_line_key)
            stream.preview_parser(wire)
        last = json.loads(progress.messages[-1][12:])
        self.assertTrue(last["complete"])
        self.assertEqual((last["path"], last["basis"]), ("a.py", "observed_fragment"))
        self.assertEqual((last["annotation_count"], last["total_lines"]), (2, 2))

    def test_verbal_decision_streams_reply_first_and_formats_tables(self):
        from otsc.native import format_readable_tables
        from otsc.quick import QuickProgress, QuickProvider
        from otsc.scheduler import Cancellation
        from otsc.settings import ModelChoice

        messages = []
        qp = QuickProgress(messages.append, {self.source}, verbal_only=True)
        qp.preview_parser('{"answer_needed":true,"reply":"Start with Cloud Run')
        self.assertEqual(messages[-1], "Reply draft: Start with Cloud Run")

        class FakeVerbal:
            choice = ModelChoice()
            def generate_json(self, *a, **kw):
                self.schema = kw["schema"]
                return {"answer_needed": True, "reply": "Use sparse union-find.", "source_ids": [self.source], "reason": "New follow-up."}

        base = FakeVerbal()
        base.source = self.source
        res = QuickProvider(base, verbal_only=True).generate(self.snapshot, "quick", Cancellation(), lambda _: None)
        self.assertIn("reply", base.schema["properties"])
        self.assertEqual(res.conversation[0].text, "Use sparse union-find.")

        table = "Trace:\n| Op | State | Count |\n|---:|---|---:|\n| 1 | add (0,0) | 1 |\nKeep a | b intact."
        formatted = format_readable_tables(table)
        self.assertIn("- Op 1 — State: add (0,0) · Count: 1", formatted)
        self.assertIn("Keep a | b intact.", formatted)

        from otsc.native import clean_inline_markdown
        self.assertEqual(clean_inline_markdown("**Assumed:** fix `two_sum` for 2 ** n"), "Assumed: fix two_sum for 2 ** n")


if __name__ == "__main__":
    unittest.main()
