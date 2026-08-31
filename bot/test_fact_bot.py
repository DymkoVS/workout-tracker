import importlib.util
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:test")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")
os.environ.setdefault("IMPORT_API_TOKEN", "test")
os.environ.setdefault("WORKOUT_BOT_TEST", "1")

SPEC = importlib.util.spec_from_file_location("fact_bot", Path(__file__).with_name("fact_bot.py"))
bot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bot)


class FactFirstTests(unittest.TestCase):
    def test_forward_date_wins_and_uses_moscow_day(self):
        message = SimpleNamespace(
            forward_date=datetime(2026, 7, 5, 22, 30, tzinfo=timezone.utc),
            date=datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(bot._message_date(message), "2026-07-06")

    def test_classifier_and_gym(self):
        text = "Грудь и дельты суперсериями, самостоятельная\nFitGround"
        self.assertEqual(
            bot._classify_title(text),
            "Грудь/дельты · самостоятельная · суперсерии",
        )
        self.assertEqual(bot._detect_gym(text), "FitGround")

    def test_source_id_is_deterministic(self):
        a = bot._source_id("2026-08-31", " text ")
        b = bot._source_id("2026-08-31", "text")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
