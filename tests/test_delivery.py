import json
import time
import unittest
from copy import deepcopy
from itertools import product

from otsc.context import ContextStore
from otsc.delivery import prepare_response
from otsc.models import Artifact
from otsc.scheduler import Cancellation, Cancelled


def scene():
    context = ContextStore()
    seen = context.add("screen", "helper.py\ndef helper():\n    return 1", "screen")
    return context, seen.id


def answer(source_id, *, code="def helper():\n\n    return 2\n", annotations=None):
    return {
        "task": "Improve the helper",
        "summary": "A useful answer.",
        "conversation": [],
        "artifacts": [
            {
                "id": "code",
                "kind": "code",
                "title": "Helper",
                "content": code,
                "language": "python",
                "path": "helper.py",
                "basis": "observed_fragment",
                "source_ids": [source_id],
                "annotations": annotations
                if annotations is not None
                else [{"line": 1, "explanation": "Define the helper."}, {"line": 3, "explanation": "Return two."}],
                "nodes": [],
                "edges": [],
            }
        ],
        "observed_files": [],
        "open_questions": [],
    }


class RepairProvider:
    def __init__(self, mode="valid"):
        self.calls = 0
        self.mode = mode
        self.last_raw_text = "original model output"
        self.input = None

    def generate_json(self, snapshot, lane, token, progress, **kwargs):
        self.calls += 1
        self.input = json.loads(kwargs["prompt"])
        assert not snapshot.observations and snapshot.verified_files == "{}"
        if self.mode == "timeout":
            token.event.wait(1)
            token.check()
        self.last_raw_text = "repair response"
        return (
            {
                "artifacts": [
                    {
                        "artifact_id": "code",
                        "annotations": [
                            {"line": 1, "explanation": "Define the helper."},
                            {"line": 3, "explanation": "Return two."},
                        ],
                    }
                ]
            }
            if self.mode == "valid"
            else {"wrong": []}
        )


class DeliveryTests(unittest.TestCase):
    def test_malformed_optional_entries_cannot_discard_valid_siblings(self):
        context, source = scene()
        base = answer(source)
        base["artifacts"][0].update(basis="example", path="")
        base["conversation"] = [
            {"source_id": source, "action": "answer", "text": "A reply", "artifact_effect": "Keep the helper"}
        ]
        base["observed_files"] = [
            {
                "path": "helper.py",
                "content": "def helper():\n    return 1",
                "first_line": 1,
                "source_ids": [source],
                "confidence": "high",
            }
        ]
        malformed = [None, True, 0, "not an entry", [], ["entry"], {}]
        fields = ("conversation", "artifacts", "observed_files")
        snapshot = context.snapshot()
        for field, item, position in product(fields, malformed, (0, 1)):
            with self.subTest(field=field, item=item, position=position):
                raw = deepcopy(base)
                raw[field].insert(position, item)
                original = deepcopy(raw)
                result = prepare_response(raw, snapshot, "deep", Cancellation(), lambda text: None)
                self.assertTrue(result.summary.startswith(base["summary"]))
                for retained in fields:
                    for expected in base[retained]:
                        self.assertIn(expected, result.model_dump()[retained])
                if isinstance(item, str) and field != "observed_files":
                    delivered = [r.text for r in result.conversation] + [a.content for a in result.artifacts]
                    self.assertIn(item, delivered)
                else:
                    self.assertTrue(result._delivery_notes)
                self.assertEqual(raw, original)
                self.assertEqual(context.snapshot(), snapshot)

    def test_artifact_field_mutations_preserve_independent_valid_code(self):
        context, source = scene()
        base = answer(source)
        base["artifacts"][0].update(basis="example", path="")
        good = base["artifacts"][0]
        values = [None, False, 0, -1, "", [], [[]], {}, {"unexpected": True}]
        snapshot = context.snapshot()
        for field, value, position in product(good, values, (0, 1)):
            with self.subTest(field=field, value=value, position=position):
                raw = deepcopy(base)
                mutant = {**deepcopy(good), "id": "mutant", field: value}
                raw["artifacts"].insert(position, mutant)
                original = deepcopy(raw)
                result = prepare_response(raw, snapshot, "deep", Cancellation(), lambda text: None)
                retained = [a for a in result.artifacts if a.id == good["id"]]
                self.assertEqual([a.model_dump() for a in retained], [good])
                result.validate_sources(snapshot.observations, {})
                self.assertEqual(raw, original)
                self.assertEqual(context.snapshot(), snapshot)

    def test_source_adjustments_preserve_content_and_unique_artifact_identities(self):
        context, source = scene()
        raw = answer(source)
        good = deepcopy(raw["artifacts"][0])
        raw["artifacts"] = [
            {**good, "source_ids": ["unknown"]},
            good,
            {**good, "id": "another-valid-artifact"},
        ]
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual(len(result.artifacts), 3)
        self.assertEqual(len({a.id for a in result.artifacts}), 3)
        self.assertTrue(all(a.content == good["content"] for a in result.artifacts))
        self.assertIn("artifact_references_adjusted", [n["reason"] for n in result._delivery_notes])

    def test_quick_summary_survives_malformed_optional_replies(self):
        context, _ = scene()
        for item in [None, True, 0, "not a reply", [], {}, {"source_id": []}]:
            with self.subTest(item=item):
                raw = {"task": "Explain", "summary": "Useful help", "conversation": [item], "open_questions": []}
                result = prepare_response(raw, context.snapshot(), "quick", Cancellation(), lambda text: None)
                self.assertEqual(result.summary, raw["summary"])
                self.assertEqual([r.text for r in result.conversation], [item] if isinstance(item, str) else [])
                self.assertEqual(result.artifacts, [])
                self.assertTrue(result._delivery_notes)

    def test_invalid_metadata_does_not_block_remaining_content(self):
        context, source = scene()
        for lane in ("quick", "deep"):
            base = answer(source)
            if lane == "quick":
                del base["artifacts"], base["observed_files"]
            malformed = [
                None,
                [],
                {k: v for k, v in base.items() if k != "task"},
                {**base, "summary": None},
                {**base, "conversation": {}},
                {**base, "open_questions": [None]},
                {**base, "unexpected": True},
            ]
            if lane == "quick":
                malformed += [
                    {**base, "conversation": [None, None]},
                    {**base, "open_questions": ["First?", "Second?"]},
                    {**base, "artifacts": []},
                ]
            else:
                malformed += [{**base, field: None} for field in ("artifacts", "observed_files")]
            for raw in malformed:
                with self.subTest(lane=lane, raw=raw):
                    result = prepare_response(raw, context.snapshot(), lane, Cancellation(), lambda text: None)
                    if isinstance(raw, dict) and raw.get("summary"):
                        self.assertEqual(result.summary, raw["summary"])
                    if isinstance(raw, dict) and raw.get("artifacts"):
                        self.assertEqual(result.artifacts[0].content, raw["artifacts"][0]["content"])
                    if raw is None or raw == []:
                        self.assertFalse(result.conversation or result.artifacts or result.summary)

    def test_repair_budget_preserves_unrelated_code_without_extra_calls(self):
        context, source = scene()
        for count, content in ((4, "pass"), (1, "#" + "x" * 24000)):
            with self.subTest(count=count, characters=len(content)):
                raw = answer(source)
                good = deepcopy(raw["artifacts"][0])
                raw["artifacts"] += [
                    {**good, "id": f"missing-notes-{i}", "content": content, "annotations": []} for i in range(count)
                ]
                provider = RepairProvider()
                result = prepare_response(
                    raw, context.snapshot(), "deep", Cancellation(), lambda text: None, provider=provider
                )
                self.assertEqual(provider.calls, 0)
                self.assertEqual([a.content for a in result.artifacts], [good["content"]] + [content] * count)
                self.assertEqual(result.summary, raw["summary"])
                self.assertEqual(sum(n["reason"] == "annotations_incomplete" for n in result._delivery_notes), count)

    def test_quick_summary_survives_a_bad_optional_conversation_citation(self):
        context, source = scene()
        raw = {
            "task": "Locate the helper",
            "summary": "The helper is in the visible code.",
            "conversation": [
                {"source_id": "missing", "action": "answer", "text": "A reply", "artifact_effect": "No change"}
            ],
            "open_questions": [],
        }
        result = prepare_response(raw, context.snapshot(), "quick", Cancellation(), lambda text: None)
        self.assertEqual(result.summary, raw["summary"])
        self.assertEqual(result.conversation[0].text, "A reply")
        self.assertEqual(result.conversation[0].source_id, source)
        self.assertEqual(result.artifacts, [])
        self.assertEqual(result._delivery_notes[0]["reason"], "reply_reference_adjusted")

    def test_bad_cache_updates_do_not_block_the_answer_or_become_observed_state(self):
        context, source = scene()
        raw = answer(source)
        raw["observed_files"] = [
            {
                "path": "helper.py",
                "content": "An invented description of unseen changes",
                "first_line": None,
                "source_ids": [source],
                "confidence": "high",
            }
        ]
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual(result.summary, raw["summary"])
        self.assertEqual(result.artifacts[0].content, raw["artifacts"][0]["content"])
        self.assertEqual(result.observed_files, [])
        self.assertFalse(any(a.kind == "patch" for a in result.artifacts))
        context.integrate(result)
        self.assertEqual(context.files, {})
        self.assertIn("file_observation_quarantined", [n["reason"] for n in result._delivery_notes])

    def test_unverified_proposals_stay_visible_without_becoming_verified_files(self):
        context, source = scene()
        raw = answer(source)
        missing = {**raw["artifacts"][0], "id": "missing", "basis": "verified_file", "path": "unseen.py"}
        uncited = {**raw["artifacts"][0], "id": "uncited", "source_ids": ["not-in-the-snapshot"]}
        raw["artifacts"] += [missing, uncited]
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual([a.id for a in result.artifacts], ["code", "missing", "uncited"])
        self.assertTrue(all(a.basis == "example" for a in result.artifacts))
        self.assertEqual(result.summary, raw["summary"])
        self.assertEqual(result.observed_files, [])
        result.validate_sources(context.snapshot().observations, {})

    def test_missing_explanations_do_not_discard_structural_code(self):
        _, source = scene()
        item = answer(source)["artifacts"][0]
        artifact = Artifact.model_validate(item)
        self.assertEqual(artifact.clean_text(), item["content"])
        self.assertIn("Return two.", artifact.annotated_text())
        partial = Artifact.model_validate({**item, "content": "if (ready) {\n\n}\n", "annotations": [item["annotations"][0]]})
        self.assertEqual(partial.clean_text(), "if (ready) {\n\n}\n")

    def test_misaligned_annotations_are_omitted_without_another_model_call(self):
        context, source = scene()
        raw = answer(source, annotations=[{"line": 4, "explanation": "An extra, misplaced explanation."}])
        provider = RepairProvider()
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None, provider=provider)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(provider.last_raw_text, "original model output")
        self.assertEqual(result.artifacts[0].content, raw["artifacts"][0]["content"])
        self.assertEqual(result.artifacts[0].source_ids, [source])
        self.assertEqual(result.artifacts[0].annotations, [])
        self.assertEqual(result.summary, raw["summary"])

    def test_unannotated_code_never_waits_for_a_slow_repair_provider(self):
        for mode in ("invalid", "timeout"):
            with self.subTest(mode=mode):
                context, source = scene()
                provider = RepairProvider(mode)
                start = time.monotonic()
                result = prepare_response(
                    answer(source, annotations=[]),
                    context.snapshot(),
                    "deep",
                    Cancellation(),
                    lambda text: None,
                    provider=provider,
                    repair_seconds=0.02,
                )
                self.assertLess(time.monotonic() - start, 0.5)
                self.assertEqual(provider.calls, 0)
                self.assertEqual(result.artifacts[0].content, answer(source)["artifacts"][0]["content"])
                self.assertEqual(result.summary, "A useful answer.")

    def test_task_cancellation_does_not_become_a_partial_response(self):
        context, source = scene()
        token = Cancellation()
        token.cancel()
        with self.assertRaises(Cancelled):
            prepare_response(
                answer(source, annotations=[]),
                context.snapshot(),
                "deep",
                token,
                lambda text: None,
                provider=RepairProvider(),
            )

    def test_only_corroborated_fragments_get_diffs_and_blank_additions_do_not_break_them(self):
        context, source = scene()
        raw = answer(source)
        raw["observed_files"] = [
            {
                "path": "helper.py",
                "content": "def helper():\n    return 1",
                "first_line": 1,
                "source_ids": [source],
                "confidence": "high",
            }
        ]
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual([a.kind for a in result.artifacts], ["code", "patch"])
        self.assertTrue(all(a.basis == "observed_fragment" for a in result.artifacts))
        self.assertEqual(result.observed_files[0].content, raw["observed_files"][0]["content"])
        result.artifacts[1].annotated_text()

    def test_unconfirmed_visual_paths_do_not_become_file_targets_or_fake_diffs(self):
        context, source = scene()
        raw = answer(source)
        raw["artifacts"][0]["path"] = "an/unseen/helper.py"
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual(result.artifacts[0].path, "")
        self.assertEqual(result.artifacts[0].basis, "example")
        self.assertEqual([a.kind for a in result.artifacts], ["code"])

    def test_a_duplicate_model_patch_does_not_erase_the_host_calculated_diff(self):
        context, source = scene()
        raw = answer(source)
        raw["observed_files"] = [
            {
                "path": "helper.py",
                "content": "def helper():\n    return 1",
                "first_line": 1,
                "source_ids": [source],
                "confidence": "high",
            }
        ]
        first = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        patch = next(a for a in first.artifacts if a.kind == "patch")
        raw["artifacts"].append(patch.model_dump())
        result = prepare_response(raw, context.snapshot(), "deep", Cancellation(), lambda text: None)
        self.assertEqual(result.summary, raw["summary"])
        self.assertEqual(len(result.artifacts), 2)
        self.assertEqual([a.id for a in result.artifacts], ["code", "code-observed-diff"])


if __name__ == "__main__":
    unittest.main()
