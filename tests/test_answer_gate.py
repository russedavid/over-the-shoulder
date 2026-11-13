import json
import threading
import unittest

import httpx

from evals.answer_gate import (
    capture_input,
    control_inputs,
    evaluate,
    historical_inputs,
    match_dispatches,
    screening_questions,
)
from evals.answer_gate_report import by_lane, cost_of_unchanged_skips, route, score_calls
from otsc.answer_routing import QUESTIONS, atomic_packet, decisions


def observation(index, at, kind, channel, speaker, text, **fields):
    return {
        "session_id": "session",
        "event": "observation",
        "at": at,
        "data": {
            "id": str(index),
            "at": at - 0.2,
            "kind": kind,
            "channel": channel,
            "speaker": speaker,
            "text": text,
            **fields,
        },
    }


def start(identity, at):
    return {
        "event": "request_started",
        "session_id": "session",
        "request_id": identity,
        "at": at,
        "snapshot_hash": identity,
    }


def finish(identity, lane, at, outcome="unchanged", elapsed=500):
    return {
        "event": "generation_finished",
        "request_id": identity,
        "session_id": "session",
        "lane": lane,
        "at": at,
        "elapsed_ms": elapsed,
        "outcome": outcome,
    }


class AnswerGateTests(unittest.TestCase):
    def test_atomic_gate_protects_screening_input_and_local_overrides(self):
        before = {"visible_text": "old line", "reading": None}
        old = capture_input(
            {"type": "capture_done", "channel": "screen", "screen": ("new line", ""), "reading": None},
            "task",
            "",
            "not_applicable",
            [],
            before,
            {"say": "prior words", "work": "prior code"},
        )[0]
        joint, metadata = atomic_packet(old)
        self.assertEqual(joint["state"], {k: v for k, v in old["state"].items() if k != "answer_routing"})
        self.assertEqual(joint["questions"]["u0"], old["questions"]["u0"])
        self.assertNotIn("prior words", str(joint["state"]))
        self.assertIn("prior words", str(joint["questions"]["say_covers"]))
        self.assertFalse(metadata["exact_screen"])
        facts = dict.fromkeys(QUESTIONS, 0.01)
        self.assertEqual(decisions(facts, metadata), {"say": "skip", "work": "skip"})
        self.assertEqual(decisions({**facts, "assumption_challenged": 0.5}, metadata)["work"], "forward")
        self.assertEqual(decisions({**facts, "spoken_repeat": 0.91, "say_covers": 0.99}, metadata)["say"], "forward")
        self.assertEqual(decisions({**facts, "reply_expected": 0.9, "answered_aloud": 0.91}, metadata)["say"], "skip")
        for overrides in ({"manual": True}, {"edited_after_screening": True}):
            self.assertEqual(
                decisions(facts, {**metadata, "exact_screen": True}, **overrides), {"say": "forward", "work": "forward"}
            )
        self.assertEqual(decisions({}, metadata), {"say": "forward", "work": "forward"})

    def test_admission_clock_and_independent_cursors(self):
        observations = [
            observation(i, t, "speech", "system", "other_people", "sample") for i, t in enumerate((1, 3, 5, 7))
        ]
        # This recording was captured before the second dispatch but arrived after it.
        observations[2]["data"]["at"] = 2
        events = [
            start("first", 2),
            finish("first", "quick", 2.5),
            finish("first", "deep", 2.5),
            start("next", 4),
            finish("next", "quick", 4.5),
            start("third", 6),
            finish("third", "quick", 6.5),
            start("work", 8),
            finish("work", "deep", 8.5, "success"),
            start("cancel", 9),
            finish("cancel", "quick", 10, "cancelled"),
        ]
        rows, excluded = match_dispatches(events, observations, "session")
        self.assertEqual(excluded, {"cancelled": 1})
        by_id = {r["request_id"]: r for r in rows}
        self.assertEqual(by_id["next"]["capture_ids"], ["e00001"])
        self.assertEqual(by_id["third"]["capture_ids"], ["e00002"])
        self.assertEqual(by_id["work"]["capture_ids"], ["e00001", "e00002", "e00003"])
        self.assertNotIn("guard", by_id["work"])
        self.assertEqual(sum("guard" in r for r in rows), 2)

    def test_rotation_boundary_and_direct_input_fall_forward(self):
        observations = [
            observation(0, 1, "speech", "system", "other_people", "sample"),
            observation(1, 4, "task", "typed", "primary_user", "Revise the task"),
        ]
        rows, _ = match_dispatches(
            [finish("orphan", "quick", 3), start("edit", 5), finish("edit", "quick", 6)], observations, "session"
        )
        self.assertEqual(rows[0]["clock"], "inferred_from_duration")
        self.assertEqual([r["guard"] for r in rows], ["unobserved dispatch boundary", "direct task or file input"])

    def test_previous_pane_state_and_screen_edits_without_future_evidence(self):
        def output(at, lane, text):
            return {
                "at": at,
                "event": "output",
                "data": {
                    "lane": lane,
                    "goal": "Use supplied evidence",
                    "response": {"conversation": [{"text": text}]},
                    "artifacts": [
                        {"id": "work", "kind": "code", "content": text},
                        {"id": "_assistance_plan", "kind": "structured", "content": "PRIVATE PLAN"},
                    ],
                },
            }

        journal = [
            observation(0, 1, "task", "typed", "primary_user", "Use supplied"),
            output(2, "deep", "old work"),
            output(3, "quick", "old speech"),
            observation(1, 4, "screen", "screen", "not_applicable", "row 1\nlimit=9\nrow 3"),
            observation(2, 5, "speech", "system", "other_people", "the limit changed"),
            observation(3, 6, "screen", "screen", "not_applicable", "row 1\nlimit=3\nrow 3"),
            output(7, "deep", "FUTURE TARGET"),
            observation(4, 8, "speech", "system", "other_people", "FUTURE QUESTION"),
        ]
        [item] = list(historical_inputs(journal, {"e00003"}))
        batch = item["batches"][0]
        self.assertEqual(batch["state"]["task"], "Use supplied evidence")
        routing = batch["state"]["answer_routing"]
        self.assertEqual(routing["last_displayed"], {"say": "old speech", "work": "old work"})
        self.assertIn("limit=9", routing["preceding_screen"]["visible_text"])
        self.assertIn("limit=3", batch["state"]["units"][0]["text"])
        self.assertEqual(routing["preceding_speech"][0]["speaker"], "other_people")
        self.assertNotIn("FUTURE", json.dumps(batch))
        self.assertNotIn("PRIVATE PLAN", json.dumps(batch))
        original = screening_questions(batch["state"]["units"])
        self.assertEqual({k: batch["questions"][k] for k in original}, original)

    def test_controls_send_neither_labels_nor_ids(self):
        for item, label in control_inputs():
            body = json.dumps(item["batches"])
            self.assertNotIn(label["id"], body)
            self.assertNotIn('"expected"', body)
            self.assertEqual(set(label["expected"]), {"say", "work"})

    def test_pending_captures_uncertainty_and_flagged_fallback(self):
        p = {
            "a": {"batches": [{"say": 0.02, "work": 0.03, "screen_flags": []}]},
            "b": {"batches": [{"say": 0.10, "work": 0.01, "screen_flags": ["u0"]}]},
            "error": {"batches": [{"error": "bad response"}]},
        }
        self.assertEqual(route(["a", "b"], p, "say", 0.10), ("forward", 0.10))
        self.assertEqual(route(["a", "b"], p, "work", 0.10), ("skip", 0.03))
        self.assertEqual(route(["b"], p, "work", 0.10, forward_flagged=True)[0], "forward")
        for cap in ("error", "missing"):
            self.assertEqual(route(["a", cap], p, "work", 0.10), ("forward", "unavailable prediction"))
        self.assertEqual(route([], p, "say", 0.10)[0], "forward")

    def test_divide_value_and_agreement_by_pane(self):
        base = {"capture_ids": ["a"], "tokens": {"input_tokens": 2000, "cached_tokens": 1500, "output_tokens": 30}}
        cs = [{**base, "lane": "say", "outcome": "success"}, {**base, "lane": "work", "outcome": "unchanged"}]
        pred = {"a": {"batches": [{"say": 0.02, "work": 0.01, "screen_flags": []}]}}
        rows = score_calls(cs, pred, 0.1)
        self.assertEqual(by_lane(rows)["say"]["updates_skipped"], 1)
        self.assertEqual(cost_of_unchanged_skips(rows)["receipts"], 1)
        self.assertAlmostEqual(cost_of_unchanged_skips(rows)["sol_fast_usd_equivalent"], 0.0029)

    def test_joint_http_shape_receipt_and_malformed_score(self):
        batch = capture_input(
            {"type": "speech", "channel": "system", "text": "What changed?"},
            "answer questions",
            "",
            "other_people",
            [],
            None,
            {"say": "", "work": ""},
        )[0]

        def handler(request):
            payload = json.loads(request.content)
            self.assertEqual(set(payload["questions"]), {"u0", "need_say", "need_work"})
            self.assertNotIn("local-test-key", str(payload))
            answers = {
                k: {"type": "noul", "noul": v} for k, v in (("u0", 0.02), ("need_say", 0.97), ("need_work", 0.02))
            }
            return httpx.Response(200, json={"model": "test-model", "answers": answers, "usage": {"input_tokens": 20}})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res = evaluate(client, "local-test-key", "test-model", batch, threading.Event())
        self.assertEqual((res["say"], res["work"], res["usage"]["input_tokens"]), (0.97, 0.02, 20))
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"answers": {}}))) as client:
            res = evaluate(client, "local-test-key", "test-model", batch, threading.Event())
        self.assertIn("error", res)
