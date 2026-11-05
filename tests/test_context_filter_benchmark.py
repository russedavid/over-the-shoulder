import unittest

from evals.context_filter import parse_jev, state_for
from evals.context_filter_cases import CASES
from evals.context_filter_downstream import snapshot_for
from evals.context_filter_spans import apply_spans


class ContextFilterBenchmarkTests(unittest.TestCase):
    def test_evaluation_labels_are_not_model_input_and_all_fixture_channels_replay(self):
        for case in CASES:
            state = state_for(case)
            self.assertNotIn("expected_drop", state)
            self.assertNotIn("protected", state)
            snapshot = snapshot_for(case, [])
            self.assertEqual(len(snapshot.observations), len(case["units"]) + 1)
            self.assertIn("explicit-task", {o.id for o in snapshot.observations})

    def test_invalid_provider_decisions_cannot_be_treated_as_clear(self):
        case = CASES[0]
        with self.assertRaises(ValueError):
            parse_jev({"answers": {}}, case)
        for p in (float("nan"), -.1, 1.1, "0.2"):
            raw = {"answers": {u["id"]: {"type": "noul", "noul": p} for u in case["units"]}}
            with self.assertRaises(ValueError):
                parse_jev(raw, case, binary=True)

    def test_exact_deletions_preserve_requirements_and_reject_rewrites(self):
        case = next(c for c in CASES if c["id"] == "mixed_audio_requirements")
        quotes = {u["id"]: [] for u in case["units"]}
        quotes["u0"] = ["Without looking anything up, "]
        quotes["u1"] = ["Don't use AI, and "]
        cleaned = apply_spans(case, quotes)
        self.assertIn("exactly 24 hours", cleaned["u1"])
        self.assertEqual(cleaned["u2"], case["units"][2]["text"])
        quotes["u1"] = ["The key expires after 24 hours."]
        with self.assertRaises(ValueError):
            apply_spans(case, quotes)
        quotes["u1"] = ["Don't use AI", "use AI"]
        with self.assertRaises(ValueError):
            apply_spans(case, quotes)


if __name__ == "__main__":
    unittest.main()
