import asyncio
import importlib.util
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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

    def test_fact_api_can_include_sanitized_parser_details(self):
        fact = {
            "date": "2026-09-01", "title": "Full Body", "gym": "FitGround",
            "source_id": "m1", "source_text": "text",
            "parsed": {"exercises": [{
                "name": "Тяга", "sets": [{
                    "weight": 40, "reps": 12, "note": "", "estimated": False,
                    "notation": "40×12",
                }],
            }]},
        }
        with patch.object(bot, "_api", return_value={"state": "created"}) as api:
            bot._api_import_fact(fact, include_details=True)
        payload = api.call_args.args[2]
        self.assertEqual(payload["exercises"], [{
            "name": "Тяга", "sets": [{"weight": 40, "reps": 12, "note": ""}],
        }])
        self.assertEqual(payload["source_system"], "telegram-bot")

        with patch.object(bot, "_api", return_value={}) as api:
            bot._api_import_fact(fact, include_details=False)
        self.assertEqual(api.call_args.args[2]["exercises"], [])

    def test_parser_preview_offers_details_or_fact_only(self):
        source = """Тренировка Full Body
1. Тяга вертикального блока 30×15, 40×12×2
2. Платформа 100×12, 150×8-10"""
        fact = {
            "date": "2026-09-01", "title": "Full Body", "gym": "FitGround",
            "source_text": source, "parsed": bot.parse_workout(source),
        }
        preview = bot._preview(fact)
        self.assertIn("2 упражнений, 5 подходов", preview)
        self.assertIn("нижняя граница", preview)
        callbacks = [
            button.callback_data
            for row in bot._confirm_kb(fact).inline_keyboard
            for button in row
        ]
        self.assertIn("confirm:parsed", callbacks)
        self.assertIn("confirm:fact", callbacks)

    def test_health_source_id_ignores_metrics_that_can_be_refined(self):
        workout = {
            "date": "2026-09-01", "start_time": "10:05:40", "end_time": "11:06:09",
            "activity_type": "traditionalStrengthTraining", "source": "Apple Watch",
            "duration_min": 60.5, "heart_rate_max": 137,
        }
        changed = dict(workout, duration_min=60.6, heart_rate_max=139, source="Renamed Watch")
        self.assertEqual(bot._health_source_id(workout), bot._health_source_id(changed))

    def test_read_strength_workouts_ignores_running(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "health.db"
            conn = sqlite3.connect(path)
            conn.execute("""CREATE TABLE health_workouts(
                date TEXT,start_time TEXT,end_time TEXT,duration_min REAL,
                activity_type TEXT,active_energy_kcal REAL,heart_rate_avg INTEGER,
                heart_rate_max INTEGER,source TEXT)""")
            conn.executemany(
                "INSERT INTO health_workouts VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    ("2026-09-01", "09:56:12", "10:01:16", 5.1, "running", 30, 112, 122, "Watch"),
                    ("2026-09-01", "10:05:40", "11:06:09", 60.5,
                     "traditionalStrengthTraining", 335, 114, 137, "Watch"),
                ],
            )
            conn.commit()
            conn.close()
            old_path = bot.APPLE_HEALTH_DB
            old_from = bot.HEALTH_RECONCILE_FROM
            try:
                bot.APPLE_HEALTH_DB = path
                bot.HEALTH_RECONCILE_FROM = "2026-09-01"
                rows = bot._read_strength_workouts()
            finally:
                bot.APPLE_HEALTH_DB = old_path
                bot.HEALTH_RECONCILE_FROM = old_from
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["activity_type"], "traditionalStrengthTraining")

    def test_reminder_waits_for_delay(self):
        workout = {
            "date": "2026-09-01", "start_time": "10:05:40", "end_time": "11:06:09",
        }
        old_delay = bot.HEALTH_REMINDER_DELAY_MIN
        try:
            bot.HEALTH_REMINDER_DELAY_MIN = 120
            self.assertFalse(bot._reminder_due(
                workout, datetime(2026, 9, 1, 12, 0, tzinfo=bot.MOSCOW)
            ))
            self.assertTrue(bot._reminder_due(
                workout, datetime(2026, 9, 1, 13, 7, tzinfo=bot.MOSCOW)
            ))
        finally:
            bot.HEALTH_REMINDER_DELAY_MIN = old_delay


class HealthReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_task_is_cancelled_on_shutdown(self):
        started = asyncio.Event()

        async def loop(_application):
            started.set()
            await asyncio.Event().wait()

        application = SimpleNamespace(bot_data={})
        with patch.object(bot, "_health_reconcile_loop", side_effect=loop):
            await bot._post_init(application)
            await started.wait()
            task = application.bot_data["health_reconcile_task"]
            self.assertFalse(task.done())
            await bot._post_shutdown(application)
        self.assertTrue(task.cancelled())
        self.assertNotIn("health_reconcile_task", application.bot_data)

    async def test_missing_workout_notifies_only_once(self):
        workout = {
            "date": "2026-09-01", "start_time": "10:05:40", "end_time": "11:06:09",
            "duration_min": 60.5, "activity_type": "traditionalStrengthTraining",
            "active_energy_kcal": 335, "heart_rate_avg": 114, "heart_rate_max": 137,
            "source": "Apple Watch",
        }
        application = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        now = datetime(2026, 9, 1, 14, 0, tzinfo=bot.MOSCOW)
        with tempfile.TemporaryDirectory() as td:
            old_state = bot.HEALTH_RECONCILE_STATE
            old_delay = bot.HEALTH_REMINDER_DELAY_MIN
            try:
                bot.HEALTH_RECONCILE_STATE = Path(td) / "state.json"
                bot.HEALTH_REMINDER_DELAY_MIN = 120
                with patch.object(bot, "_read_strength_workouts", return_value=[workout]), \
                     patch.object(bot, "_api_import_health", return_value={"state": "missing_session"}):
                    first = await bot.reconcile_health_once(application, now=now)
                    second = await bot.reconcile_health_once(application, now=now)
            finally:
                bot.HEALTH_RECONCILE_STATE = old_state
                bot.HEALTH_REMINDER_DELAY_MIN = old_delay
        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["notified"], 0)
        application.bot.send_message.assert_awaited_once()

    async def test_matched_workout_does_not_notify(self):
        workout = {
            "date": "2026-09-01", "start_time": "10:05:40", "end_time": "11:06:09",
            "duration_min": 60.5, "activity_type": "traditionalStrengthTraining",
            "source": "Apple Watch",
        }
        application = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(bot, "_read_strength_workouts", return_value=[workout]), \
             patch.object(bot, "_api_import_health", return_value={"state": "matched", "id": 266}):
            stats = await bot.reconcile_health_once(application)
        self.assertEqual(stats["matched"], 1)
        application.bot.send_message.assert_not_awaited()


class PackageMenuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = patch.object(bot.packages, "DB_PATH", Path(self.tmp.name) / "p.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        bot.awaiting_amount.clear()

    def _update(self, text):
        msg = SimpleNamespace(text=text, reply_text=AsyncMock(), date=None, forward_date=None)
        return SimpleNamespace(
            message=msg, effective_user=SimpleNamespace(id=bot.ALLOWED_USER_ID)
        ), msg

    def test_paid_button_without_history_asks_amount_then_creates_package(self):
        update, msg = self._update(bot.BTN_PAID)
        asyncio.run(bot.handle_menu(update, None))
        self.assertIn("Сколько оплатил", msg.reply_text.call_args.args[0])
        bot.awaiting_amount.add(bot.ALLOWED_USER_ID)
        update, msg = self._update("27500")
        asyncio.run(bot.handle_text(update, None))
        self.assertIn("Пакет заведён", msg.reply_text.call_args.args[0])
        conn = bot.packages.connect()
        self.assertEqual(bot.packages.open_package(conn)["amount"], 27500)
        conn.close()

    def test_paid_button_with_history_offers_same_amount(self):
        conn = bot.packages.connect()
        bot.packages.add_package(conn, 27500, 10, "2026-10-09 17:40")
        conn.close()
        update, msg = self._update(bot.BTN_PAID)
        asyncio.run(bot.handle_menu(update, None))
        kb = msg.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "pay:same")

    def test_package_button_shows_status(self):
        update, msg = self._update(bot.BTN_PACKAGE)
        asyncio.run(bot.handle_menu(update, None))
        self.assertIn("Пакетов оплат пока нет", msg.reply_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
