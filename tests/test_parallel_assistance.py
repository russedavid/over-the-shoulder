import json
import threading
import time
import unittest

from otsc.context import ContextStore
from otsc.models import Artifact, Assistance, ConversationResponse
from otsc.parallel_assistance import CategoryCoordinator, VisualProvider, WorkJSONProvider
from otsc.scheduler import Cancellation
from otsc.settings import ModelChoice


def answer(lane, source, text="result"):
    return Assistance(
        task="Task",
        summary=text if lane == "deep" else "",
        observed_files=[],
        open_questions=[],
        conversation=[ConversationResponse(source_id=source, action="answer", text=text, artifact_effect="")]
        if lane == "quick"
        else [],
        artifacts=[
            Artifact(
                id=lane,
                title=lane,
                kind="image" if lane == "visual" else "explanation",
                content=json.dumps({"status": "pending", "prompt": text}) if lane == "visual" else text,
                language="",
                path="",
                basis="discussion",
                source_ids=[source],
                annotations=[],
                nodes=[],
                edges=[],
            )
        ]
        if lane != "quick"
        else [],
    )


class ParallelTests(unittest.TestCase):
    def test_all_three_start_together_and_publish_without_each_other(self):
        for slow in ("quick", "deep", "visual"):
            with self.subTest(slow=slow):
                context = ContextStore()
                context.set_goal("Create code, explain it aloud and draw the design")
                entered = {lane: threading.Event() for lane in ("quick", "deep", "visual")}
                release = threading.Event()
                snapshots = {}

                class Provider:
                    def generate(self, snapshot, lane, token, progress):
                        snapshots[lane] = snapshot
                        entered[lane].set()
                        if lane == slow:
                            release.wait(3)
                        token.check()
                        return answer(lane, snapshot.observations[0].id, lane)

                c = CategoryCoordinator(context, lambda _: Provider())
                try:
                    self.assertTrue(c.request(manual=True))
                    for event in entered.values():
                        self.assertTrue(event.wait(1))
                    self.assertIs(snapshots["quick"], snapshots["deep"])
                    self.assertIs(snapshots["deep"], snapshots["visual"])
                    delivered = []
                    deadline = time.monotonic() + 2
                    while len(delivered) < 2 and time.monotonic() < deadline:
                        e = c.events.get(timeout=0.5)
                        if e["type"] == "result":
                            self.assertNotEqual(e["job"].lane, slow)
                            self.assertTrue(c.accept(e))
                            delivered.append(e["job"].lane)
                    self.assertEqual(len(delivered), 2)
                    self.assertIn(slow, c.active_lanes)
                    release.set()
                    while slow not in delivered:
                        e = c.events.get(timeout=2)
                        if e["type"] == "result":
                            self.assertTrue(c.accept(e))
                            delivered.append(e["job"].lane)
                    self.assertEqual(len(c.current.conversation), 1)
                    self.assertEqual({a.id for a in c.current.artifacts}, {"deep", "visual"})
                    self.assertFalse(c.active_lanes)
                finally:
                    release.set()
                    c.close()

    def test_idle_lanes_advance_while_another_lane_is_busy(self):
        context = ContextStore()
        context.set_goal("Task")
        release = threading.Event()
        deep_started = threading.Event()
        calls = []

        class Provider:
            def generate(self, snapshot, lane, token, progress):
                calls.append((lane, snapshot.evidence_revision))
                if lane == "deep":
                    deep_started.set()
                    release.wait(3)
                token.check()
                return answer(lane, snapshot.observations[-1].id, str(snapshot.evidence_revision))

        c = CategoryCoordinator(context, lambda _: Provider())
        try:
            c.request(manual=True)
            self.assertTrue(deep_started.wait(1))
            finished = set()
            while len(finished) < 2:
                e = c.events.get(timeout=2)
                if e["type"] == "result":
                    c.accept(e)
                    finished.add(e["job"].lane)
            context.add("speech", "A new question", "system", "other_people")
            c.request()
            self.assertEqual(sum(lane == "deep" for lane, _ in calls), 1)
            newer = []
            while len(newer) < 2:
                e = c.events.get(timeout=2)
                if e["type"] == "result":
                    self.assertNotEqual(e["job"].lane, "deep")
                    c.accept(e)
                    newer.append(e)
            latest_reply = c.current.conversation[0].text
            release.set()
            while "deep" in c.active_lanes:
                e = c.events.get(timeout=2)
                if e["type"] == "result":
                    c.accept(e)
            self.assertEqual(c.current.conversation[0].text, latest_reply)
        finally:
            release.set()
            c.close()

    def test_superseded_task_rejects_all_categories(self):
        context = ContextStore()
        context.set_goal("Old")
        release = threading.Event()

        class Provider:
            def generate(self, snapshot, lane, token, progress):
                release.wait(2)
                return answer(lane, snapshot.observations[0].id)

        c = CategoryCoordinator(context, lambda _: Provider())
        try:
            c.request(manual=True)
            context.set_goal("New")
            release.set()
            seen = 0
            while seen < 3:
                e = c.events.get(timeout=2)
                if e["type"] == "result":
                    self.assertFalse(c.accept(e))
                    seen += 1
            self.assertIsNone(c.current)
        finally:
            release.set()
            c.close()

    def test_visual_decision_can_skip_or_request_an_image_independently(self):
        context = ContextStore()
        context.set_goal("Draw the system")
        source = context.observations[0].id

        class Base:
            choice = ModelChoice()

            def generate_json(self, *args, **kwargs):
                self.lane = args[1]
                return {
                    "needed": True,
                    "reason": "Diagram requested",
                    "task": "System design",
                    "source_ids": [source],
                    "visual": {
                        "action": "generate",
                        "prompt": "Readable client, API and database diagram",
                        "caption": "Design",
                    },
                }

        base = Base()
        result = VisualProvider(base).generate(context.snapshot(), "visual", Cancellation(), lambda _: None)
        self.assertEqual(base.lane, "visual")
        self.assertEqual(result.artifacts[0].id, "visual")
        self.assertEqual(json.loads(result.artifacts[0].content)["status"], "pending")

    def test_visual_codex_transport_does_not_share_the_work_lock(self):
        from otsc.codex_server import server_for

        self.assertIsNot(server_for("visual"), server_for("deep"))

    def test_work_scope_does_not_request_other_categories(self):
        class Base:
            def generate_json(self, *args, **kwargs):
                return kwargs["system"]

        result = WorkJSONProvider(Base()).generate_json(system="Task instructions")
        self.assertIn("Do not produce conversation replies or image/diagram sections", result)


if __name__ == "__main__":
    unittest.main()


class CategoryRetentionTests(unittest.TestCase):
    def test_restored_work_survives_a_new_verbal_result(self):
        from otsc.scheduler import Job

        context = ContextStore()
        context.set_goal("Saved task")
        source = context.observations[0].id
        context.integrate(answer("deep", source, "saved code"))
        coordinator = CategoryCoordinator(context, lambda _: None)
        try:
            job = Job("reply", context.snapshot(), "quick", Cancellation())
            coordinator.lane_jobs["quick"] = job
            coordinator.active_lanes.add("quick")
            self.assertTrue(
                coordinator.accept({"type": "result", "job": job, "response": answer("quick", source, "new words")})
            )
            self.assertEqual(coordinator.current.artifacts[0].content, "saved code")
            self.assertEqual(coordinator.current.conversation[0].text, "new words")
        finally:
            coordinator.close()

    def test_quarantined_display_history_does_not_seed_generation(self):
        context = ContextStore()
        context.set_goal("Fresh context")
        coordinator = CategoryCoordinator(context, lambda _: None)
        try:
            coordinator.current = answer("deep", context.observations[0].id, "Display-only old answer")
            coordinator.restore_context_state()
            self.assertEqual(coordinator.category_results, {})
        finally:
            coordinator.close()

    def test_verbal_lane_can_decline_unnecessary_speech_on_manual_help(self):
        from otsc.models import NoAnswerUpdate
        from otsc.quick import QuickProvider

        context = ContextStore()
        context.set_goal("Write the algorithm; no other participants")

        class Base:
            choice = ModelChoice()

            def generate_json(self, *args, **kwargs):
                return {
                    "answer_needed": False,
                    "source_ids": [],
                    "response": None,
                    "reason": "No spoken reply is needed.",
                }

        result = QuickProvider(Base(), verbal_only=True).generate(
            context.snapshot(), "quick", Cancellation(), lambda _: None
        )
        self.assertIsInstance(result, NoAnswerUpdate)

    def test_say_handoff_conditions_work_and_falls_forward_on_timeout(self):
        context = ContextStore()
        context.set_goal("Design request queue workflow")
        seen_cues = []

        class FastQuick:
            def generate(self, snapshot, lane, token, progress):
                if lane == "deep":
                    seen_cues.append(snapshot.current_say_cues)
                return answer(lane, snapshot.observations[0].id, "- Pilot: 20 req/s, 2s p95" if lane == "quick" else "work")

        c = CategoryCoordinator(context, lambda _: FastQuick(), say_handoff_seconds=1.0)
        try:
            self.assertTrue(c.request(manual=True))
            got = set()
            while len(got) < 3:
                e = c.events.get(timeout=2)
                if e["type"] == "result":
                    c.accept(e)
                    got.add(e["job"].lane)
            self.assertEqual(seen_cues, ["- Pilot: 20 req/s, 2s p95"])
        finally:
            c.close()

        # Timeout fallback: slow quick streams a preview and deep proceeds cleanly at the cap.
        release = threading.Event()
        preview_seen = []

        class SlowQuick:
            def generate(self, snapshot, lane, token, progress):
                if lane == "quick":
                    progress("Reply draft: - Pilot: partial preview")
                    release.wait(2)
                elif lane == "deep":
                    preview_seen.append(snapshot.current_say_cues)
                return answer(lane, snapshot.observations[0].id, lane)

        c2 = CategoryCoordinator(context, lambda _: SlowQuick(), say_handoff_seconds=0.12)
        try:
            self.assertTrue(c2.request(manual=True))
            deadline = time.monotonic() + 1.5
            deep_done = False
            while not deep_done and time.monotonic() < deadline:
                e = c2.events.get(timeout=0.5)
                if e["type"] == "result" and e["job"].lane == "deep":
                    deep_done = True
            self.assertTrue(deep_done)
            self.assertEqual(preview_seen, ["- Pilot: partial preview"])
        finally:
            release.set()
            c2.close()

    def test_say_handoff_cancellation_wakes_work_immediately(self):
        context = ContextStore()
        context.set_goal("Task")
        release = threading.Event()
        quick_started = threading.Event()

        class SlowQuick:
            def generate(self, snapshot, lane, token, progress):
                if lane == "quick":
                    quick_started.set()
                    release.wait(5)
                token.check()
                return answer(lane, snapshot.observations[0].id, lane)

        c = CategoryCoordinator(context, lambda _: SlowQuick(), say_handoff_seconds=5.5)
        try:
            self.assertTrue(c.request(manual=True))
            self.assertTrue(quick_started.wait(1))
            t0 = time.monotonic()
            c.cancel()
            cancelled_deep = False
            while not cancelled_deep and time.monotonic() - t0 < 1.0:
                e = c.events.get(timeout=0.5)
                if e["type"] == "cancelled" and e["job"].lane == "deep":
                    cancelled_deep = True
            self.assertTrue(cancelled_deep)
            self.assertLess(time.monotonic() - t0, 0.5)
        finally:
            release.set()
            c.close()
