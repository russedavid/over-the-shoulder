import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from otsc.context import ContextStore
from otsc.practice import PracticeDeck, PracticePrompt, load_decks
from otsc.sessions import SessionDocument, checkpoint
from otsc.settings import ModelChoice, Settings
from otsc.task_setup import FastModel, TaskSetup, default_practice_goal, load_setups, save_setup, setup_from_benchmark
from otsc.telemetry import digest


class TaskSetupTests(unittest.TestCase):
    def test_live_restore_migrates_old_sol_profile_and_preserves_new_explicit_choices(self):
        choice = ModelChoice(provider="codex", model="gpt-6.2-sol", reasoning="high", fast_mode=True,
                             fast_tier="ultrafast", max_tokens=4096)
        explicit = TaskSetup(id="test", title="Custom", goal="Original goal", models={"deep":choice})
        old = explicit.model_dump(exclude={"model_defaults_version"})
        migrated = TaskSetup.from_saved(old).for_live()
        self.assertEqual((migrated.models["deep"].reasoning, migrated.models["deep"].service_tier), ("medium", "priority"))
        self.assertEqual(migrated.goal, explicit.goal)
        self.assertEqual(migrated.models["deep"].max_tokens, 4096)
        self.assertEqual(TaskSetup.from_saved(explicit.model_dump()).for_live().models["deep"], choice)

    def setup_record(self):
        setup = TaskSetup(
            id="design",
            title="Design assistance",
            goal="Understand the customer's workflow.\n",
            models={"deep": ModelChoice(provider="codex", model="recorded-model", reasoning="low")},
            parallel_reasoning=True,
            combined_deep=True,
            fast_model=FastModel(),
        )
        setup.context_hash = digest(setup.goal)
        setup.configuration_hash = digest(setup.configuration())
        return setup

    def test_task_model_overrides_do_not_mutate_saved_defaults(self):
        defaults = Settings()
        before = defaults.model_dump(mode="json")
        setup = self.setup_record()
        effective = setup.apply(defaults)
        self.assertEqual(effective.deep.model, "recorded-model")
        self.assertEqual(defaults.model_dump(mode="json"), before)
        effective.deep.model = "edited-model"
        customized = setup.with_settings(effective)
        self.assertIn("model settings", customized.differences(setup.goal.strip(), {}))
        self.assertEqual(setup.models["deep"].model, "recorded-model")
        self.assertEqual(defaults.model_dump(mode="json"), before)

    def test_local_context_is_preserved_exactly_and_corruption_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            setup = self.setup_record()
            path = save_setup(setup, directory)
            restored = load_setups(directory)[-1]
            self.assertEqual(restored.model_dump(), setup.model_dump())
            self.assertEqual(restored.goal, setup.goal)
            data = json.loads(path.read_text())
            data["goal"] += "Changed context"
            path.write_text(json.dumps(data))
            errors = []
            self.assertEqual([s.id for s in load_setups(directory, errors=errors)], ["general"])
            self.assertTrue(errors)

    def test_practice_and_live_share_context_without_changing_coding_default(self):
        setup = self.setup_record()
        deck = PracticeDeck(
            id="design",
            title="Design",
            setup=setup,
            prompts=[PracticePrompt(id="first", text="Discover the workflow.")],
        )
        self.assertEqual(deck.task_goal(), setup.goal)
        baseline = PracticeDeck(id="code", title="Code", prompts=deck.prompts)
        self.assertEqual(baseline.task_goal(), default_practice_goal())
        self.assertNotIn("Discover the workflow", setup.goal)

    def test_task_setup_survives_checkpoint_without_becoming_provider_metadata(self):
        context = ContextStore(clock=lambda: 1000)
        setup = self.setup_record()
        context.set_goal(setup.goal)
        before = context.snapshot().prompt_context()
        coordinator = SimpleNamespace(current=None, history=[], pinned=False, artifact_bases={})
        document = checkpoint(context, coordinator)
        document.task_setup = setup
        restored = SessionDocument.model_validate_json(document.model_dump_json())
        self.assertEqual(restored.task_setup.model_dump(), setup.model_dump())
        self.assertEqual(context.snapshot().prompt_context(), before)
        self.assertNotIn("task_setup", before)
        damaged = document.model_dump()
        damaged["task_setup"] = {"unexpected": "bad optional metadata"}
        recovered = SessionDocument.model_validate(damaged)
        self.assertIsNone(recovered.task_setup)
        self.assertEqual(recovered.context.goal, context.goal)

    def test_benchmark_import_rejects_changed_context_and_excludes_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "calls").mkdir()
            goal = "Ask about current requirements.\n"
            defaults = Settings()
            roles = ("quick", "deep", "planner", "context_builder", "image")
            manifest = {
                "context_hash": digest(goal),
                "models": {r: getattr(defaults, r).model_dump() for r in roles},
                "parallel_reasoning": True,
                "combined_deep": True,
                "product": {"prompt_hash": "a" * 64, "schema_hash": "b" * 64},
            }
            (root / "context.txt").write_text(goal)
            (root / "manifest.json").write_text(json.dumps(manifest))
            fast = defaults.deep.model_copy(update=FastModel().model_dump())
            (root / "calls/0001-deep.json").write_text(
                json.dumps(
                    {"lane": "deep", "model": fast.model_dump(), "response": {"hidden_answer": "Do not load me"}}
                )
            )
            setup = setup_from_benchmark(root, identity="test", title="Recorded setup")
            self.assertEqual(setup.goal, goal)
            self.assertNotIn("hidden_answer", setup.model_dump_json())
            self.assertEqual(setup.models["deep"].model_dump(), manifest["models"]["deep"])
            (root / "context.txt").write_text(goal + "extra")
            with self.assertRaisesRegex(ValueError, "context"):
                setup_from_benchmark(root, identity="test", title="Recorded setup")

    def test_bad_optional_practice_deck_does_not_hide_bundled_decks(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("otsc.practice.app_directory", return_value=Path(directory)),
        ):
            folder = Path(directory) / "practice-decks"
            folder.mkdir()
            (folder / "bad.json").write_text("{broken")
            errors = []
            decks = load_decks(errors=errors)
            self.assertIn("walkthrough", [d.id for d in decks])
            self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
