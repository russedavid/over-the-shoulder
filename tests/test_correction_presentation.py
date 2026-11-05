import json
import unittest
from types import SimpleNamespace

from otsc.code_rendering import draft_document
from otsc.context import ContextStore
from otsc.diff_rendering import render_diff
from otsc.planning import WorkProgress
from otsc.streaming import content_preview
from otsc.workspace import cached_diff_base


class CorrectionPresentationTests(unittest.TestCase):
    def test_replacement_blocks_keep_every_deleted_statement_and_old_number(self):
        before = "start()\nold_a()\nold_b()\nkeep()\nold_c()\nold_d()\nend()\n"
        after = "start()\nnew_a()\nkeep()\nnew_b()\nnew_c()\nnew_d()\nend()\n"
        _, document = render_diff(before, after, path="example.py", first_line=40)
        removed = [(r.old_line, r.new_line, r.text) for r in document.rows if r.kind == "remove"]
        self.assertEqual(removed, [(41, None, "old_a()"), (42, None, "old_b()"),
                                   (44, None, "old_c()"), (45, None, "old_d()")])
        self.assertTrue(all(r.old_line is None for r in document.rows if r.kind == "add"))
        self.assertFalse(any(r.emphasis or r.kind in {"change", "indent"} for r in document.rows))

    def snapshot(self, code="value = 1\nreturn value", identity="screen-current"):
        context = ContextStore()
        context.set_goal("Revise the visible code.")
        numbered = "\n".join(f"{n} | {line}" for n, line in enumerate(code.splitlines(), 40))
        text = "Editor: sample.py\n" + numbered
        context.add(
            "screen",
            text,
            "screen",
            observation_id=identity,
            reading={
                "facts": [],
                "inferred_task": "",
                "uncertainties": [],
                "important_details": [],
                "visible_text": text,
                "code_blocks": [{"path": "sample.py", "raw_text": numbered, "gutter_separator": " | "}],
            },
        )
        return context

    def test_current_mapped_source_is_usable_without_a_cached_copy(self):
        context = self.snapshot()
        snapshot = context.snapshot()
        base = cached_diff_base(snapshot, SimpleNamespace(path="sample.py", source_ids=["screen-current"]))
        self.assertEqual((base.first_line, base.content), (40, "value = 1\nreturn value"))
        data = dict(
            content="value = 2\nreturn value",
            path="sample.py",
            language="python",
            basis="observed_fragment",
            source_ids=["screen-current"],
            complete=False,
        )
        document, compared = draft_document(snapshot, data)
        self.assertFalse(compared)
        self.assertEqual(document.rows[0].new_line, 40)
        self.assertEqual(document.text, data["content"])
        # The complete source block can be compared before annotations arrive.
        document, compared = draft_document(snapshot, {**data, "complete": True})
        self.assertTrue(compared)
        self.assertTrue(document.diff)
        self.assertEqual([(r.old_line, r.text) for r in document.rows if r.kind == "remove"], [(40, "value = 1")])
        self.assertEqual([(r.new_line, r.text) for r in document.rows if r.kind == "add"], [(40, "value = 2")])

    def test_conflicting_cited_regions_do_not_invent_a_baseline(self):
        context = self.snapshot()
        text = "sample.py\n40 | value = 9\n41 | return value"
        context.add(
            "screen",
            text,
            "screen",
            observation_id="other-version",
            reading={
                "facts": [],
                "inferred_task": "",
                "uncertainties": [],
                "important_details": [],
                "visible_text": text,
                "code_blocks": [
                    {"path": "sample.py", "raw_text": "40 | value = 9\n41 | return value", "gutter_separator": " | "}
                ],
            },
        )
        self.assertIsNone(
            cached_diff_base(
                context.snapshot(), SimpleNamespace(path="sample.py", source_ids=["screen-current", "other-version"])
            )
        )

    def test_streaming_prefix_does_not_claim_unreceived_tail_was_deleted(self):
        context = self.snapshot("first = 1\nsecond = 2\nreturn second")
        data = dict(content="first = 3", path="sample.py", language="python", basis="observed_fragment",
                    source_ids=["screen-current"], complete=False)
        partial, compared = draft_document(context.snapshot(), data)
        self.assertFalse(compared)
        self.assertEqual([r.text for r in partial.rows], ["first = 3"])
        complete, compared = draft_document(context.snapshot(), {**data, "complete": True})
        self.assertTrue(compared)
        self.assertEqual([r.text for r in complete.rows if r.kind == "remove"],
                         ["first = 1", "second = 2", "return second"])

    def test_unused_null_does_not_start_or_complete_work(self):
        context = self.snapshot()

        class Progress:
            def __init__(self):
                self.messages, self.events = [], []

            def __call__(self, message):
                self.messages.append(message)

            def record(self, event, **fields):
                self.events.append(event)

        progress = Progress()
        stream = WorkProgress(progress, context.snapshot())
        prefix = '{"decision":{"answer_needed":true},"outputs":[{"key":"implementation","text":null,"code":'
        stream.preview_parser(prefix)
        self.assertFalse(progress.messages)
        self.assertFalse(stream.complete_reported)
        stream.preview_parser(
            prefix + '{"language":"python","path":"sample.py","basis":"observed_fragment","content":"value = 2",'
        )
        stream.flush()
        last = json.loads(progress.messages[-1][12:])
        self.assertEqual(last["content"], "value = 2")
        self.assertEqual(last["path"], "sample.py")
        self.assertEqual(progress.events.count("work_content_complete"), 1)
        self.assertEqual(content_preview('{"result":{"optional":null}}')["content"], "null")


if __name__ == "__main__":
    unittest.main()
