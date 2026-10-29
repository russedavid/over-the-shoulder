import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from otsc.context import ContextStore
from otsc.models import Assistance
from otsc.output_history import OutputHistory
from otsc.session_archive import SessionArchive
from otsc.sessions import checkpoint, load_session
from otsc.settings import Settings, load_settings, save_settings


class SessionArchiveTests(unittest.TestCase):
    def test_storage_defaults_on_and_respects_a_later_explicit_opt_out(self):
        self.assertTrue(Settings().local_session_memory)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.assertTrue(load_settings(directory).local_session_memory)
            settings = Settings(local_session_memory=False)
            save_settings(settings, directory)
            self.assertFalse(load_settings(directory).local_session_memory)

    def test_full_text_and_outputs_survive_live_history_expiration_and_close(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            archive = SessionArchive(directory)
            context = ContextStore(clock=lambda: 1000, observation_sink=archive.observation)
            context.set_goal("A synthetic task session")
            context.add("speech", "The project needs a memory latency benchmark.", "system", "other_people", at=1000)
            context.add("screen", "Synthetic code excerpt", "screen", at=1001, image_path="/private/screen.png")
            context.add("speech", "A later question", "microphone", "primary_user", at=1500)
            self.assertFalse(any("latency benchmark" in item.text for item in context.observations))
            history = OutputHistory(limit=1, on_append=archive.output)
            for number in range(3):
                response = Assistance(task="Example", summary=f"Response {number}", artifacts=[], conversation=[], observed_files=[], open_questions=[])
                history.append(response, session_id=context.session_id, goal=context.goal, lane="deep")
            coordinator = SimpleNamespace(current=response, history=[response], pinned=False)
            document = checkpoint(context, coordinator, output_history=history)
            self.assertTrue(archive.checkpoint(context.session_id, document))
            archive.close()
            self.assertEqual(archive.error, "")
            path = directory / ("session-" + context.session_id + ".jsonl")
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertTrue(any("latency benchmark" in row["data"].get("text", "") for row in rows))
            self.assertEqual([row["data"]["response"]["summary"] for row in rows if row["event"] == "output"],
                             ["Response 0", "Response 1", "Response 2"])
            self.assertEqual(len(history.entries), 1)
            self.assertNotIn("/private/screen.png", path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            saved = load_session(directory / ("autosave-" + context.session_id + ".json"))
            self.assertEqual(saved.context.goal, context.goal)

    def test_new_tasks_get_distinct_archives_and_restored_source_ids_stay_consistent(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = SessionArchive(temporary)
            context = ContextStore(observation_sink=archive.observation)
            original_id = context.session_id
            context.add("speech", "An earlier statement", "system", observation_id="obs-restored", at=100)
            context.clear()
            context.add("speech", "A new task", "system", at=200)
            archive.close()
            first = Path(temporary) / ("session-" + original_id + ".jsonl")
            second = Path(temporary) / ("session-" + context.session_id + ".jsonl")
            self.assertNotEqual(first, second)
            self.assertTrue(first.exists() and second.exists())
            self.assertEqual(json.loads(first.read_text().splitlines()[0])["data"]["id"], "obs-restored")
