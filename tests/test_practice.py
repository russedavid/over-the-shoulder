import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from otsc.context import ContextStore
from otsc.interviewer import InterviewBrief
from otsc.output_history import OutputHistory
from otsc.practice import PracticeDeck, PracticeLog, PracticeState, load_decks
from otsc.practice_review import collect_records, export_review, request_timings
from otsc.session_archive import SessionArchive
from otsc.sessions import SessionDocument, checkpoint, load_session, save_session
from otsc.settings import CODEX_ROLES, ModelChoice, Settings


class PracticeTests(unittest.TestCase):
    def setUp(self):
        self.decks = load_decks(Path(__file__).resolve().parents[1] / "otsc" / "practice_decks.json")
        self.state = PracticeState(deck=self.decks[0], started_at=1)
        self.context = ContextStore(clock=lambda: 100)
        self.state.session_ids.append(self.context.session_id)

    def deliver(self, kind="question", at=100, card_id=""):
        pending = self.state.prepare(kind, card_id=card_id, clicked_at=at - 1)
        observation = self.context.add("note", pending.text, "typed", "other_people", at=at,
                                       observation_id=pending.id, task_edit=False)
        self.assertIsNotNone(observation)
        self.state.commit(pending, at)
        return pending

    def test_decks_and_cursor_commit_only_after_delivery(self):
        self.assertEqual([d.id for d in self.decks], ["walkthrough", "review_drill"])
        self.assertEqual(sum(len(d.prompts) for d in self.decks), 6)
        pending = self.state.prepare("question")
        self.assertEqual(self.state.cursor, 0)
        self.assertIsNone(self.state.current)
        self.state.commit(pending, 10)
        self.assertEqual(self.state.cursor, 1)
        with self.assertRaises(ValueError):
            self.state.commit(pending, 11)
        self.assertEqual(self.state.cursor, 1)

    def test_adaptive_turns_consume_only_delivered_dialogue_and_survive_restore(self):
        brief = InterviewBrief(situation="Warehouse manager", facts=["Private fact about shift coverage"])
        state = PracticeState(deck=PracticeDeck(id="warehouse", title="Warehouse", interviewer=brief))
        provider = Mock()
        provider.generate_json.return_value = {"utterance": "Where would you start?"}
        opening = state.prepare("question")
        with self.assertRaises(ValueError):
            state.commit(opening, 10)
        utterance = state.generate_question(provider, None, lambda _: None, elapsed_seconds=0)
        opening_input = json.loads(provider.generate_json.call_args.kwargs["prompt"])
        self.assertEqual(opening_input["public_situation"], brief.situation)
        self.assertNotIn(brief.facts[0], str(opening_input))
        self.assertNotIn("private_case", opening_input)
        state.commit(opening.model_copy(update={"text": utterance}), 10)
        self.assertEqual(state.current.text, utterance)
        with self.assertRaisesRegex(ValueError, "your answer"):
            state.generate_question(provider, None, lambda _: None, elapsed_seconds=2)
        self.assertEqual(provider.generate_json.call_count, 1)
        observation = self.context.add("note", "Who covers the late shift?", "typed", "primary_user", at=11)
        state.hear_candidate(observation)
        state.hear_candidate(observation)
        state.hear_candidate(self.context.add("note", "Another speaker.", "typed", "other_people", at=12))
        restored = PracticeState.model_validate_json(state.model_dump_json())
        self.assertEqual(restored.interviewer_dialogue(), [{"speaker":"interviewer","text":utterance},
                         {"speaker":"candidate","text":"Who covers the late shift?"}])
        restored.generate_question(provider, None, lambda _: None, elapsed_seconds=70)
        args, kw = provider.generate_json.call_args
        self.assertEqual(args[1], "interviewer")
        self.assertFalse(args[0].observations or args[0].goal or args[0].workspace)
        self.assertEqual(json.loads(kw["prompt"])["dialogue"], restored.interviewer_dialogue())
        self.assertEqual(json.loads(kw["prompt"])["private_case"]["facts"], brief.facts)
        self.assertNotIn(brief.facts[0], str(self.context.snapshot().prompt_context()))

    def test_mock_speed_changes_only_codex_tiers(self):
        live = Settings()
        baseline = live.model_dump()
        mock = live.practice_models()
        for role in CODEX_ROLES:
            model = getattr(mock, role)
            self.assertEqual((model.model, model.reasoning, model.service_tier), ("gpt-6.2-sol", "medium", "default"))
            self.assertEqual(getattr(live, role).service_tier, "priority")
        self.assertEqual(mock.image, live.image)
        self.assertEqual(live.model_dump(), baseline)
        live.quick = ModelChoice(provider="compatible", model="custom")
        self.assertEqual(live.practice_models().quick, live.quick)
        live.practice_standard_speed = False
        self.assertEqual(live.practice_models().deep.service_tier, "priority")

    def test_cards_cannot_advance_or_reveal_future_requirements(self):
        self.state = PracticeState(deck=self.decks[0])
        self.deliver()
        self.assertNotIn("limits", [c.id for c in self.state.available_cards()])
        with self.assertRaises(ValueError):
            self.state.prepare("clarification", card_id="limits")
        first = self.state.available_cards()[0]
        self.deliver("clarification", at=101, card_id=first.id)
        self.assertEqual(self.state.cursor, 1)
        with self.assertRaises(ValueError):
            self.state.prepare("clarification", card_id=first.id)

    def test_conversational_question_preserves_task_and_has_no_future_deck(self):
        self.context.set_goal("Practice coding")
        revision = self.context.task_revision
        self.context.add("speech", "I'll describe my approach.", "microphone", "primary_user", at=99)
        self.deliver()
        snapshot = self.context.snapshot()
        self.assertEqual(self.context.task_revision, revision)
        self.assertEqual(snapshot.observations[-1].speaker, "other_people")
        serialized = json.dumps(snapshot.model_dump(), default=str) if hasattr(snapshot, "model_dump") else str(snapshot)
        for question in self.state.deck.prompts[1:]:
            self.assertNotIn(question.text, serialized)
        self.context.add("note", "A real manual task change", "typed", "primary_user")
        self.assertGreater(self.context.task_revision, revision)

    def test_finish_and_exhausted_deck_do_not_duplicate_questions(self):
        for index in range(len(self.state.deck.prompts)):
            self.deliver(at=100 + index)
        with self.assertRaises(ValueError):
            self.state.prepare("question")
        self.deliver("closing", at=150)
        self.assertFalse(self.state.active)
        self.assertEqual(self.state.finished_at, 150)
        with self.assertRaises(ValueError):
            self.state.prepare("question")

    def test_checkpoint_preserves_controls_outside_context_and_old_sessions_load(self):
        self.deliver()
        coordinator = SimpleNamespace(current=None, history=[], pinned=False)
        document = checkpoint(self.context, coordinator)
        document.practice = self.state
        with tempfile.TemporaryDirectory() as root:
            path = save_session(document, Path(root) / "session.json")
            restored = load_session(path)
        self.assertEqual(restored.practice.cursor, 1)
        self.assertEqual(restored.practice.current.text, self.state.current.text)
        self.assertNotIn("practice", restored.context.model_dump())
        data = document.model_dump()
        del data["practice"]
        self.assertIsNone(SessionDocument.model_validate(data).practice)
        data["practice"] = {"cursor": 9000, "deck": self.state.deck.model_dump()}
        self.assertIsNone(SessionDocument.model_validate(data).practice)

    def test_late_results_and_speech_stay_with_their_question(self):
        self.deliver(at=100)
        old = self.context.snapshot()
        self.deliver(at=110)
        log = PracticeLog(self.state)
        job = SimpleNamespace(snapshot=old, request_id="old", lane="quick", started=time.monotonic())
        log.model_event({"type": "result", "job": job}, current=False)
        self.assertEqual(log.rows()[-1]["question_id"], "q01")
        self.assertFalse(log.rows()[-1]["data"]["current"])
        observation = self.context.add("speech", "Earlier answer.", "microphone", "primary_user", at=109)
        log.observation(observation)
        self.assertEqual(log.rows()[-1]["question_id"], "q01")

    def test_bounded_log_and_storage_failure_do_not_interrupt_flow(self):
        def broken(_):
            raise OSError("Full disk")
        log = PracticeLog(self.state, broken, max_bytes=1000)
        for _ in range(20):
            log.record("view", {"text": "x" * 200})
        self.assertLessEqual(log.bytes, 1000)
        self.assertGreater(log.omitted, 0)
        self.assertEqual(log.error, "OSError")

    def test_readable_metric_ignores_plan_and_formatting(self):
        self.deliver()
        log = PracticeLog(self.state)
        job = SimpleNamespace(snapshot=self.context.snapshot(), request_id="r", lane="deep", started=time.monotonic())
        for message in ("Planning", 'Work draft: {"content":"**"}', 'Work draft: {"content":"null"}'):
            log.model_event({"type": "progress", "job": job, "message": message}, current=True)
        self.assertFalse(log.first_readable)
        for _ in range(2):
            log.model_event({"type": "progress", "job": job, "message": 'Work draft: {"content":"def assign"}'}, current=True)
        self.assertEqual(sum(r["event"] == "first_readable" for r in log.rows()), 1)
        timings = request_timings(log.rows(), [])
        self.assertIsNotNone(timings[0]["readable_seconds"])
        self.assertIsNone(timings[0]["visible_seconds"])
        self.assertIsNone(timings[0]["finished_seconds"])

    def test_review_merges_archive_and_memory_escapes_content_and_excludes_future(self):
        from otsc.models import Assistance

        self.deliver()
        log = PracticeLog(self.state)
        observation = self.context.add("speech", "<script>alert('x')</script>", "microphone", "primary_user", at=103)
        log.observation(observation)
        response = Assistance(task="Test", summary="", artifacts=[], observed_files=[], conversation=[], open_questions=[])
        output = OutputHistory().append(response, session_id=self.context.session_id, goal="Test", lane="quick", identity="r:quick", at=104)
        log.output(output)
        log.record("view", {"main_image": "../../credentials.png", "main_visible_text": "<unsafe>"}, at=105)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, OTSC_DATA_DIR=root):
            archive = SessionArchive()
            archive.observation(self.context.session_id, observation)
            archive.output(output)
            archive.close()
            rows = list(collect_records(self.state, log.rows()))
            self.assertEqual(sum(r["event"] == "observation" for r in rows), 1)
            self.assertEqual(sum(r["event"] == "output" for r in rows), 1)
            path = export_review(self.state, log.rows())
            html = path.read_text()
            self.assertIn("&lt;script&gt;", html)
            self.assertNotIn("<script>", html)
            self.assertNotIn('src="../../', html)
            exported = path.with_suffix(".json").read_text()
            for question in self.state.deck.prompts[1:]:
                self.assertNotIn(question.text, html)
                self.assertNotIn(question.text, exported)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_drawing_plan_and_suppressed_duplicate_are_not_new_readable_answers(self):
        from otsc.models import Artifact, Assistance

        self.deliver()
        log = PracticeLog(self.state)
        response = Assistance(task="Test", summary="", observed_files=[], conversation=[], open_questions=[],
                              artifacts=[Artifact(id="image", title="Diagram", kind="image",
                              content='{"prompt":"Draw a diagram", "status":"pending"}', language="", path="",
                              basis="discussion", source_ids=[], annotations=[], nodes=[], edges=[])])
        for lane, duplicate in (("visual", False), ("deep", True)):
            job = SimpleNamespace(snapshot=self.context.snapshot(), request_id="test", lane=lane, started=time.monotonic())
            log.model_event({"type": "started", "job": job}, current=True)
            log.model_event({"type": "result", "job": job, "response": response, "duplicate": duplicate}, current=True)
        self.assertFalse(log.first_readable)
        self.assertEqual(log.rows()[-1]["data"]["duplicate"], True)


if __name__ == "__main__":
    unittest.main()
