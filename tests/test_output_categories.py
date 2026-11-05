import unittest

from otsc.models import Artifact, Assistance, ConversationResponse
from otsc.output_browser import BrowserState, OutputBrowser, artifact_key
from otsc.output_categories import SAY, VISUAL, WORK, CategoryBrowser
from otsc.output_history import OutputHistory


def artifact(identity, text, kind="explanation"):
    return Artifact(
        id=identity,
        title=identity,
        kind=kind,
        content=text,
        language="",
        path="",
        basis="discussion",
        source_ids=["s"],
        annotations=[],
        nodes=[],
        edges=[],
    )


def response(*artifacts, reply="", summary=""):
    return Assistance(
        task="Task",
        summary=summary,
        artifacts=list(artifacts),
        observed_files=[],
        open_questions=[],
        conversation=[ConversationResponse(source_id="s", action="answer", text=reply, artifact_effect="")]
        if reply
        else [],
    )


class CategoryTests(unittest.TestCase):
    def setUp(self):
        self.browser = CategoryBrowser()
        self.history = OutputHistory()

    def add(self, answer, lane="deep"):
        entry = self.history.append(answer, session_id="session", goal="Task", lane=lane)
        self.browser.ingest(entry)
        return entry

    def test_exactly_three_stable_categories_even_with_novel_output_names(self):
        self.assertEqual([r[0] for r in self.browser.rows()], [SAY, WORK, VISUAL])
        for n in range(90):
            self.add(response(artifact(f"new_{n}", str(n))))
        self.assertEqual([r[1] for r in self.browser.rows()], ["Say", "Code & Answers", "Visuals"])
        self.assertLessEqual(len(self.browser.state.types), 64)
        BrowserState.model_validate(self.browser.state.model_dump())

    def test_latest_speech_and_work_do_not_replace_each_other(self):
        self.add(response(artifact("algorithm", "answer 1")))
        work = self.browser.state.types[WORK].versions[-1].id
        self.add(response(reply="I would use a queue."), lane="quick")
        self.assertEqual(self.browser.state.types[WORK].versions[-1].id, work)
        self.add(response(artifact("new_answer", "answer 2")))
        self.browser.select_type(SAY, follow=True)
        self.assertEqual(self.browser.visible.response.conversation[0].text, "I would use a queue.")

    def test_visible_say_follows_while_work_selection_is_held(self):
        self.add(response(artifact("work", "Keep this work selected")))
        work = self.browser.visible.id
        self.browser.visible_keys.add(SAY)
        self.browser.resume_type(SAY)
        self.add(response(reply="First reply"), lane="quick")
        self.add(response(reply="Second reply"), lane="quick")
        self.assertEqual(self.browser.active_key, WORK)
        self.assertEqual(self.browser.visible.id, work)
        self.assertEqual(self.browser.state.types[SAY].visible.response.conversation[0].text, "Second reply")
        self.assertEqual(self.browser.state.types[SAY].newer_count, 0)

    def test_say_history_hold_and_resume_do_not_switch_main_category(self):
        self.browser.visible_keys.add(SAY)
        self.browser.resume_type(SAY)
        self.add(response(artifact("work", "Work")))
        for text in ("One", "Two"):
            self.add(response(reply=text), lane="quick")
        self.browser.select_type(SAY, follow=True)
        self.browser.select_type(WORK)
        self.assertTrue(self.browser.state.types[SAY].following)
        self.browser.select_type(SAY)
        self.browser.move(-1)
        self.browser.select_type(WORK)
        self.add(response(reply="Three"), lane="quick")
        self.assertEqual(self.browser.state.types[SAY].visible.response.conversation[0].text, "One")
        self.assertEqual(self.browser.state.types[SAY].newer_count, 2)
        self.browser.resume_type(SAY)
        self.assertEqual(self.browser.active_key, WORK)
        self.assertEqual(self.browser.state.types[SAY].visible.response.conversation[0].text, "Three")

    def test_carried_artifacts_do_not_create_new_category_versions(self):
        self.add(response(artifact("code", "stable")))
        self.add(response(reply="Okay."), lane="quick")
        self.assertEqual(len(self.browser.state.types[WORK].versions), 1)

    def test_one_latest_reply_not_a_list_of_alternatives(self):
        r = response(reply="First")
        r.conversation.append(r.conversation[0].model_copy(update={"text": "Latest"}))
        self.add(r, lane="quick")
        self.browser.select_type(SAY, follow=True)
        self.assertEqual([r.text for r in self.browser.visible.response.conversation], ["Latest"])

    def test_pending_image_preserves_last_ready_and_pinned_work(self):
        self.add(response(artifact("work", "original")))
        self.browser.select_type(WORK)
        held = self.browser.visible.id
        ready = artifact("design", '{"status":"ready","asset_id":"first"}', "image")
        self.add(response(ready), lane="visual")
        self.assertEqual(self.browser.visible.id, held)
        self.browser.select_type(VISUAL, follow=True)
        last = self.browser.visible.id
        self.add(
            response(ready.model_copy(update={"content": '{"status":"pending","prompt":"revise"}'})), lane="visual"
        )
        self.assertEqual(self.browser.visible.id, last)
        self.assertEqual(self.browser.current.status, "pending")
        self.assertEqual(len(self.browser.current.versions), 1)
        self.add(response(ready.model_copy(update={"content": '{"status":"ready","asset_id":"second"}'})), lane="image")
        self.assertNotEqual(self.browser.visible.id, last)
        self.assertEqual(self.browser.current.status, "")

    def test_category_history_stays_in_category_and_restores(self):
        self.add(response(artifact("code", "old")))
        self.browser.select_type(WORK)
        held = self.browser.visible.id
        self.add(response(reply="Say this"), lane="quick")
        self.add(response(artifact("explanation", "new")))
        self.assertEqual(self.browser.visible.id, held)
        self.assertTrue(self.browser.move(1))
        self.assertEqual(self.browser.visible.artifact.content, "new")
        self.assertTrue(self.browser.frozen)
        restored = CategoryBrowser(BrowserState.model_validate(self.browser.state.model_dump()))
        self.assertEqual(restored.visible.id, self.browser.visible.id)
        self.assertEqual(len(restored.rows()), 3)

    def test_legacy_sessions_migrate_without_losing_held_work(self):
        old = OutputBrowser()
        history = OutputHistory()
        for text in ("old", "new"):
            entry = history.append(
                response(artifact("custom_answer", text)), session_id="session", goal="Task", lane="deep"
            )
            old.ingest(entry)
            if text == "old":
                old.select_type(artifact_key("custom_answer"))
        migrated = CategoryBrowser(BrowserState.model_validate(old.state.model_dump()))
        self.assertEqual(migrated.active_key, WORK)
        self.assertEqual(migrated.visible.artifact.content, "old")
        self.assertEqual(migrated.newer_count, 1)
        BrowserState.model_validate(migrated.state.model_dump())

    def test_legacy_held_secondary_output_keeps_its_exact_content(self):
        old = OutputBrowser()
        history = OutputHistory()
        entry = history.append(
            response(artifact("primary", "main answer"), artifact("secondary", "held detail")),
            session_id="session",
            goal="Task",
            lane="deep",
        )
        old.ingest(entry)
        old.select_type(artifact_key("secondary"))
        migrated = CategoryBrowser(BrowserState.model_validate(old.state.model_dump()))
        self.assertEqual(migrated.active_key, WORK)
        self.assertEqual(migrated.visible.artifact.content, "held detail")
        self.assertTrue(migrated.frozen)

    def test_renamed_same_content_does_not_inflate_category_badge(self):
        self.add(response(artifact("first_name", "same")))
        self.add(response(artifact("renamed", "same")))
        self.assertEqual(len(self.browser.state.types[WORK].versions), 1)

    def test_bad_visual_descriptor_does_not_crash_other_categories(self):
        self.add(response(artifact("picture", "[]", "image"), artifact("answer", "still useful")))
        self.assertEqual(self.browser.state.types[VISUAL].status, "failed")
        self.assertEqual(self.browser.state.types[WORK].versions[-1].artifact.content, "still useful")


if __name__ == "__main__":
    unittest.main()
