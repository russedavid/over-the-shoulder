import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from otsc.context import ContextStore
from otsc.models import NoAnswerUpdate
from otsc.scheduler import Coordinator
from otsc.settings import Settings, load_settings, save_settings


class RequestLimitTests(unittest.TestCase):
    def test_form_accepts_twelve_thousand_and_higher_positive_limits(self):
        self.assertEqual(Settings().hourly_requests, 12000)
        self.assertEqual(Settings(hourly_requests=24000).hourly_requests, 24000)
        with self.assertRaises(ValidationError):
            Settings(hourly_requests=0)

    def test_old_factory_limit_migrates_but_custom_and_new_explicit_limits_survive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for old_limit, expected in ((120, 12000), (600, 600), (1000, 1000)):
                old = Settings(configured=True).model_dump()
                old.update(model_defaults_version=3, hourly_requests=old_limit)
                for _ in range(2):  # An older running window can save its old setting again.
                    (root / "settings.json").write_text(json.dumps(old))
                    loaded = load_settings(root)
                    self.assertEqual(loaded.hourly_requests, expected)
                    save_settings(loaded, root)
                    self.assertEqual(load_settings(root), loaded)
            save_settings(Settings(hourly_requests=120), root)
            self.assertEqual(load_settings(root).hourly_requests, 120)

    def test_both_schedulers_enforce_the_new_limit_and_expire_rolling_hour_entries(self):
        class Provider:
            def generate(self, *args):
                return NoAnswerUpdate(reason="Synthetic unchanged input")

        for independent in (False, True):
            with self.subTest(independent=independent):
                context = ContextStore()
                context.set_goal("Synthetic")
                coordinator = Coordinator(context, lambda _: Provider(), independent_quick=independent)
                try:
                    self.assertEqual(coordinator.hourly_limit, 12000)
                    with patch("otsc.scheduler.time.monotonic", return_value=10000):
                        coordinator.calls = [10000] * 11999
                        self.assertTrue(coordinator.request(manual=True))
                        self.assertEqual(len(coordinator.calls), 12000)
                        self.assertFalse(coordinator.request(manual=True))
                        coordinator.calls[0] = 6399
                        self.assertTrue(coordinator.request(manual=True))
                        self.assertEqual(len(coordinator.calls), 12000)
                finally:
                    coordinator.close()
