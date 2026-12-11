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
            "date": "2026-09-01", "title": "Full Body", "gym": "FitGround", "client_id": 0,
            "source_text": source, "parsed": bot.parse_workout(source),
        }
        preview = bot._preview(fact)
        self.assertIn("2 упражнений, 5 подходов", preview)
        self.assertIn("150×8", preview)
        callbacks = [
            button.callback_data
            for row in bot._draft_view(fact)["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn(f"w:{fact['revision']}:confirm:parsed", callbacks)
        self.assertIn(f"w:{fact['revision']}:confirm:fact", callbacks)

    def test_catalog_includes_clean_unclassified_and_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            atlas = Path(tmp) / "atlas.db"
            with sqlite3.connect(atlas) as db:
                db.executescript("""
                    CREATE TABLE exercises(id,normalized_name,kind);
                    CREATE TABLE exercise_aliases(normalized_alias,exercise_id);
                    INSERT INTO exercises VALUES
                        (1,'жим ногами','compound'), (2,'суперсет',''),
                        (3,'разгибания сидя',''), (4,'жим 15-12-10-10',''),
                        (5,'отжуманя от пола','');
                    INSERT INTO exercise_aliases VALUES
                        ('платформа',1), ('старая связка',2),
                        ('разгибания сидя вариант',3), ('жим вариант',4);
                """)
            with patch.object(bot, "ATLAS_DB", atlas):
                self.assertEqual(bot._known_exercises(), {
                    "жим ногами", "разгибания сидя", "отжуманя от пола",
                    "платформа", "разгибания сидя вариант",
                })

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
            message=msg, effective_user=SimpleNamespace(id=bot.ALLOWED_USER_ID),
            effective_chat=SimpleNamespace(type="private"),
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


class TwoAthleteDraftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.pending.clear()
        bot.awaiting_amount.clear()
        config = patch.object(bot, "OLGA_CLIENT_ID", 87)
        config.start()
        self.addCleanup(config.stop)
        self.addCleanup(bot.pending.clear)
        self.message_id = 300
        catalog = patch.object(bot, "_known_exercises", return_value={"тяга", "платформа"})
        catalog.start()
        self.addCleanup(catalog.stop)
        gyms = patch.object(bot, "_api_gyms", return_value=["FitGround", "TopGym"])
        gyms.start()
        self.addCleanup(gyms.stop)

    def _update(self, **data):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=bot.ALLOWED_USER_ID),
            effective_chat=SimpleNamespace(type="private"), **data,
        )

    async def _text(self, value, reply_to=None):
        self.message_id += 1
        msg = SimpleNamespace(
            message_id=self.message_id, text=value, reply_to_message=reply_to,
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=self.message_id + 1000)),
            date=datetime(2026, 11, 18, 12, tzinfo=timezone.utc), forward_date=None,
        )
        await bot.handle_text(self._update(message=msg), None)
        return msg

    async def _tap(self, data):
        self.message_id += 1
        q = SimpleNamespace(
            data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=self.message_id))),
        )
        await bot.handle_callback(self._update(callback_query=q), None)
        return q

    def _draft(self, msg):
        return bot.pending[bot.ALLOWED_USER_ID, msg.message_id]

    def _button(self, msg, action):
        return f"w:{self._draft(msg)['revision']}:{action}"

    async def _select(self, msg, athlete, gym="auto"):
        """Выбирает спортсмена и, если нужно, подтверждает зал.

        gym="auto" — подтвердить зал, распознанный в тексте (или оставить вопрос,
        если зал не распознан); gym=None — остановиться на вопросе о зале.
        """
        q = await self._tap(self._button(msg, f"athlete:{athlete}"))
        gyms = self._draft(msg).get("gyms")
        if gyms is not None:
            if gym == "auto":
                gym = self._draft(msg).get("gym")
            if gym in gyms:
                q = await self._tap(self._button(msg, f"gym:{gyms.index(gym)}"))
        return q

    async def test_fast_sends_keep_two_drafts_and_save_in_reverse_order(self):
        a = await self._text("FitGround\n1. Тяга 40×8")
        b = await self._text("Ольга:\nFitGround\n1. Тяга 50×8")
        for msg in (a, b):
            prompt = msg.reply_text.call_args.kwargs
            self.assertIn("Чья это тренировка?", prompt["text"])
            self.assertTrue(prompt["quote"])
            self.assertNotIn("client_id", self._draft(msg))
        first_choice = self._button(a, "athlete:vladimir")
        with patch.object(bot, "_api", side_effect=[
            {"state": "created", "id": 81, "slots": 1, "sets": 1},
            {"state": "created", "id": 71, "slots": 1, "sets": 1},
        ]) as api, patch.object(bot.packages, "connect") as ledger:
            refused = await self._tap(self._button(b, "confirm:parsed"))
            self.assertIn("подтверди спортсмена", refused.answer.call_args.args[0])
            await self._select(b, "olga")
            await self._tap(first_choice)
            await self._tap(self._button(a, "gym:0"))
            api.assert_not_called()
            saved_b = await self._tap(self._button(b, "confirm:parsed"))
            saved_a = await self._tap(self._button(a, "confirm:parsed"))
            ledger.assert_not_called()
        olga, vladimir = [call.args[2] for call in api.call_args_list]
        self.assertEqual((olga["client_id"], olga["source_text"], olga["exercises"][0]["sets"][0]["weight"]),
                         (87, b.text, 50))
        self.assertEqual((vladimir["source_text"], vladimir["exercises"][0]["sets"][0]["weight"]),
                         (a.text, 40))
        self.assertNotIn("client_id", vladimir)
        self.assertTrue(olga["explicit_actions"])
        # Вопрос про тренера задаётся обоим спортсменам, кнопки ведут на их пакет.
        for saved, athlete, session in ((saved_b, "olga", 81), (saved_a, "vladimir", 71)):
            self.assertIn("Это была тренировка с тренером?",
                          saved.edit_message_text.call_args.args[0])
            buttons = saved.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(buttons[-1][0].callback_data,
                             f"pk:coach:{athlete}:{session}:2026-11-18")
        self.assertFalse(bot.pending)

    async def test_canceled_draft_and_stale_buttons_cannot_touch_another(self):
        a = await self._text("FitGround\n1. Тяга 40×8")
        await self._select(a, "olga")
        old_actions = [self._button(a, action) for action in ("athlete", "confirm:fact", "date")]
        b = await self._text("FitGround\nНовый текст")
        await self._tap(self._button(a, "cancel"))
        draft = self._draft(b).copy()
        with patch.object(bot, "_api") as api:
            for action in old_actions + ["confirm:fact", "cancel", "gym:FitGround"]:
                await self._tap(action)
            api.assert_not_called()
        self.assertEqual(self._draft(b), draft)

    async def test_date_replies_and_gym_buttons_keep_their_draft(self):
        a = await self._text("  1. Тяга 40×8  ")
        b = await self._text("Ольга\nFitGround\n1. Неизвестное 35×8")
        with patch.object(bot, "_api_gyms", return_value=["TopGym", "FitGround"]):
            await self._select(a, "vladimir")
            await self._select(b, "olga")
        with patch.object(bot, "_api") as api:
            await self._tap(self._button(a, "confirm:fact"))
            api.assert_not_called()
        await self._tap(self._button(a, "gym:0"))
        before = self._button(a, "confirm:parsed")
        a_prompt = await self._tap(self._button(a, "date"))
        b_prompt = await self._tap(self._button(b, "date"))
        a_reply = a_prompt.message.reply_text.return_value
        b_reply = b_prompt.message.reply_text.return_value
        invalid = await self._text("31.02.2026", a_reply)
        await self._text("02.11.2026", invalid.reply_text.return_value)
        await self._text("03.11.2026", b_reply)
        with patch.object(bot, "_api", side_effect=[
            {"state": "created", "id": 71, "slots": 1, "sets": 1},
            {"state": "created", "id": 81},
        ]) as api:
            await self._tap(before)
            api.assert_not_called()
            await self._tap(self._button(a, "confirm:parsed"))
            saved = await self._tap(self._button(b, "confirm:fact"))
        v, o = [call.args[2] for call in api.call_args_list]
        self.assertEqual((v["date"], v["gym"], v["source_text"]), ("2026-11-02", "TopGym", a.text))
        self.assertEqual((o["date"], o["gym"], o["source_text"]), ("2026-11-03", "FitGround", b.text))
        self.assertEqual(v["source_id"], bot._source_id("2026-11-02", a.text))
        self.assertEqual(o["exercises"], [])
        self.assertIn("Новых подходов не добавлено", saved.edit_message_text.call_args.args[0])

    async def test_partial_preview_and_explicit_single_plan(self):
        msg = await self._text("FitGround\n1. Тяга 40×8\n  2. Сведения 3к до 15×3")
        preview = await self._select(msg, "vladimir")
        text = preview.edit_message_text.call_args.kwargs["text"]
        self.assertIn("1 упражнений, 1 подходов", text)
        self.assertIn("  2. Сведения 3к до 15×3", text)
        with patch.object(bot, "_api", side_effect=[
            {"state": "choose_plan", "sessions": [{"id": 31, "label": "План", "status": "planned"}]},
            {"state": "completed_plan", "id": 31, "slots": 1, "sets": 1},
        ]) as api:
            partial = await self._tap(self._button(msg, "confirm:parsed"))
            text = partial.edit_message_text.call_args.kwargs["text"]
            self.assertIn("Разобрано не всё: 1 строка", text)
            self.assertIn("2. Сведения 3к до 15×3", text)
            api.assert_not_called()
            plan = await self._tap(self._button(msg, "confirm-partial"))
            self.assertIn("какой план отметить выполненным", plan.edit_message_text.call_args.kwargs["text"])
            await self._tap(self._button(msg, "target:31"))
        self.assertEqual(api.call_args.args[2]["target_session_id"], 31)
        self.assertEqual(api.call_args.args[2]["source_text"], msg.text)
        self.assertEqual(len(api.call_args.args[2]["exercises"]), 1)

    async def test_partial_parse_requires_confirmation_and_can_return(self):
        msg = await self._text("FitGround\n1. Тяга 40×8\n  2. Сведения 3к до 15×3")
        await self._select(msg, "vladimir")
        with patch.object(bot, "_api") as api:
            partial = await self._tap(self._button(msg, "confirm:parsed"))
            text = partial.edit_message_text.call_args.kwargs["text"]
            self.assertIn("Разобрано не всё: 1 строка", text)
            self.assertIn("2. Сведения 3к до 15×3", text)
            api.assert_not_called()
            back = await self._tap(self._button(msg, "back"))
            self.assertIn("Парсер", back.edit_message_text.call_args.kwargs["text"])
        with patch.object(bot, "_api", return_value={"state": "created", "id": 72}) as api:
            await self._tap(self._button(msg, "confirm:fact"))
        self.assertEqual(api.call_args.args[2]["exercises"], [])

    async def test_complete_parse_saves_without_partial_confirmation(self):
        msg = await self._text("FitGround\n1. Тяга 40×8")
        await self._select(msg, "vladimir")
        with patch.object(bot, "_api", return_value={"state": "created", "id": 73}) as api:
            await self._tap(self._button(msg, "confirm:parsed"))
        self.assertEqual(api.call_args.args[2]["exercises"][0]["name"], "Тяга")

    async def test_unavailable_catalog_still_allows_original_to_be_saved(self):
        msg = await self._text("Тренировка в FitGround\n1. Тяга 40×8")
        with patch.object(bot, "_known_exercises", side_effect=sqlite3.Error), self.assertLogs(bot.log):
            await self._select(msg, "vladimir")
        with patch.object(bot, "_api", return_value={"state": "created", "id": 71}) as api:
            await self._tap(self._button(msg, "confirm:fact"))
        req = api.call_args.args[2]
        self.assertEqual((req["source_text"], req["exercises"]), (msg.text, []))

    def test_previous_gym_reads_last_done_before_date(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "atlas.db"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE clients(id,login);
                    CREATE TABLE gyms(id,name);
                    CREATE TABLE planned_sessions(id,client_id,date,status,gym_id);
                    INSERT INTO clients VALUES (7,'Vladimir'),(8,'Olga');
                    INSERT INTO gyms VALUES (1,'TopGym'),(2,'FitGround');
                    INSERT INTO planned_sessions VALUES
                      (1,7,'2026-11-01','done',1),
                      (2,7,'2026-11-10','done',2),
                      (3,7,'2026-11-11','skipped',1),
                      (4,7,'2026-11-12','done',NULL);
                """)
            with patch.object(bot, "ATLAS_DB", path):
                self.assertEqual(
                    bot._previous_gym({"client_id": 0, "date": "2026-11-12"}),
                    ("FitGround", "2026-11-10"),
                )
                self.assertIsNone(bot._previous_gym({"client_id": 8, "date": "2026-11-12"}))

    async def test_gym_is_confirmed_with_text_and_previous_context(self):
        msg = await self._text("Топ\n1. Тяга 40×8")
        with patch.object(bot, "_previous_gym", return_value=("FitGround", "2026-11-10")), \
                patch.object(bot, "_api_gyms", return_value=["FitGround", "TopGym"]):
            asked = await self._select(msg, "vladimir", gym=None)
        text = asked.edit_message_text.call_args.kwargs["text"]
        self.assertIn("В тексте указан <b>TopGym</b>", text)
        self.assertIn("предыдущая тренировка — <b>FitGround</b> · 10.11.2026 (Вт)", text)
        self.assertIn("Подтверди зал", text)
        self.assertEqual(self._draft(msg)["gym_hint"].startswith("В тексте указан"), True)
        with patch.object(bot, "_api") as api:
            refused = await self._tap(self._button(msg, "confirm:fact"))
            self.assertIn("Сначала закончи выбор", refused.answer.call_args.args[0])
            api.assert_not_called()
        chosen = await self._tap(self._button(msg, "gym:0"))
        self.assertNotIn("gym_hint", self._draft(msg))
        self.assertIn("🏋 FitGround", chosen.edit_message_text.call_args.kwargs["text"])
        with patch.object(bot, "_api", return_value={"state": "created", "id": 91}) as api:
            await self._tap(self._button(msg, "confirm:fact"))
        self.assertEqual(api.call_args.args[2]["gym"], "FitGround")

    async def test_gym_is_confirmed_even_when_text_matches_previous(self):
        msg = await self._text("FitGround\n1. Тяга 40×8")
        with patch.object(bot, "_previous_gym", return_value=("FitGround", "2026-11-10")):
            asked = await self._select(msg, "vladimir", gym=None)
        text = asked.edit_message_text.call_args.kwargs["text"]
        self.assertIn("В тексте указан <b>FitGround</b>", text)
        self.assertIn("предыдущая тренировка — <b>FitGround</b> · 10.11.2026 (Вт)", text)
        with patch.object(bot, "_api") as api:
            refused = await self._tap(self._button(msg, "confirm:fact"))
            self.assertIn("Сначала закончи выбор", refused.answer.call_args.args[0])
            api.assert_not_called()
        with patch.object(bot, "_api", return_value={"state": "created", "id": 92}) as api:
            await self._tap(self._button(msg, "gym:0"))
            await self._tap(self._button(msg, "confirm:fact"))
        self.assertEqual(api.call_args.args[2]["gym"], "FitGround")

    async def test_gym_is_confirmed_when_history_is_unavailable(self):
        msg = await self._text("TopGym\n1. Тяга 40×8")
        with patch.object(bot, "_previous_gym", side_effect=sqlite3.Error):
            asked = await self._select(msg, "vladimir", gym=None)
        text = asked.edit_message_text.call_args.kwargs["text"]
        self.assertIn("В тексте указан <b>TopGym</b>", text)
        self.assertNotIn("предыдущая тренировка", text)
        with patch.object(bot, "_api", return_value={"state": "created", "id": 93}) as api:
            await self._tap(self._button(msg, "gym:1"))
            await self._tap(self._button(msg, "confirm:fact"))
        self.assertEqual(api.call_args.args[2]["gym"], "TopGym")

    async def test_gym_question_suggests_previous_gym_when_text_has_none(self):
        msg = await self._text("1. Тяга 40×8")
        with patch.object(bot, "_previous_gym", return_value=("FitGround", "2026-11-10")):
            asked = await self._select(msg, "vladimir", gym=None)
        text = asked.edit_message_text.call_args.kwargs["text"]
        self.assertIn("В тексте зал не указан", text)
        self.assertIn("Предыдущая тренировка — <b>FitGround</b> · 10.11.2026 (Вт)", text)
        self.assertIn("В каком зале была тренировка?", text)

    async def test_switching_athlete_reasks_gym_with_text_guess(self):
        msg = await self._text("Топ\n1. Тяга 40×8")
        with patch.object(bot, "_previous_gym", return_value=None):
            await self._select(msg, "vladimir", gym="FitGround")
        self.assertEqual(self._draft(msg)["gym"], "FitGround")
        await self._tap(self._button(msg, "athlete"))
        with patch.object(bot, "_previous_gym", return_value=None):
            asked = await self._select(msg, "olga", gym=None)
        text = asked.edit_message_text.call_args.kwargs["text"]
        self.assertIn("В тексте указан <b>TopGym</b>", text)
        self.assertNotIn("FitGround", text)

    async def test_existing_session_requires_explicit_choice_and_sends_only_text(self):
        original = "FitGround\n1. Тяга 40×8"
        msg = await self._text(original)
        await self._select(msg, "olga")
        first = self._button(msg, "confirm:parsed")
        results = [
            {"state": "duplicate_date", "sessions": [
                {"id": 31, "label": "Утром", "status": "done"},
                {"id": 32, "label": "Вечером", "status": "done"},
            ]},
            {"state": "supplemented", "id": 32},
        ]
        with patch.object(bot, "_api", side_effect=results) as api:
            choice = await self._tap(first)
            text = choice.edit_message_text.call_args.kwargs["text"]
            self.assertIn("Ольга", text)
            self.assertIn("проверь спортсмена, дату и сессию", text)
            await self._tap(first)
            self.assertEqual(api.call_count, 1)
            callback = self._button(msg, "target:32")
            preview = await self._tap(callback)
            text = preview.edit_message_text.call_args.kwargs["text"]
            self.assertIn("Ольга", text)
            self.assertIn("18.11.2026", text)
            self.assertIn("Сессия №32 · Вечером", text)
            await self._tap(callback)
            self.assertEqual(api.call_count, 1)
            approval = self._button(msg, "confirm-supplement")
            saved = await self._tap(approval)
            await self._tap(approval)
            self.assertEqual(api.call_count, 2)
        payload = api.call_args.args[2]
        self.assertEqual(payload["target_session_id"], 32)
        self.assertEqual(payload["source_text"], original)
        self.assertEqual(payload["exercises"], [])
        self.assertTrue(payload["supplement"])
        self.assertIsNone(saved.edit_message_text.call_args.kwargs["reply_markup"])

    async def test_repeated_supplement_does_not_offer_a_package_charge(self):
        msg = await self._text("Ольга\nFitGround\n1. Тяга 40×8")
        await self._select(msg, "olga")
        with patch.object(bot, "_api", return_value={
            "state": "duplicate_source", "source_kind": "supplement", "id": 32,
        }):
            saved = await self._tap(self._button(msg, "confirm:parsed"))
        self.assertIsNone(saved.edit_message_text.call_args.kwargs["reply_markup"])

    async def test_changing_date_or_athlete_invalidates_supplement_confirmation(self):
        for change in ("athlete", "date"):
            with self.subTest(change=change):
                msg = await self._text("Ольга\nFitGround\n1. Тяга 40×8")
                await self._select(msg, "olga")
                with patch.object(bot, "_api", return_value={"state": "duplicate_date", "sessions": [
                    {"id": 296, "label": "Проверка", "status": "done"},
                ]}) as api:
                    await self._tap(self._button(msg, "confirm:fact"))
                    await self._tap(self._button(msg, "target:296"))
                    old = self._button(msg, "confirm-supplement")
                    q = await self._tap(self._button(msg, change))
                    if change == "date":
                        await self._text("02.11.2026", q.message.reply_text.return_value)
                    else:
                        await self._select(msg, "vladimir")
                    await self._tap(old)
                    self.assertEqual(api.call_count, 1)
                    self.assertNotIn("supplement_target", self._draft(msg))

    async def test_apple_health_remains_with_primary_while_olga_is_selected(self):
        msg = await self._text("FitGround\nСиловая")
        await self._select(msg, "olga")
        self.assertIn("Ольга", bot._preview(self._draft(msg)))
        data = {
            "date": "2026-11-18", "start_time": "11:10:00", "end_time": "12:10:00",
            "activity_type": "traditionalStrengthTraining",
        }
        with patch.object(bot, "_api", return_value={"state": "matched"}) as api:
            bot._api_import_health(data)
        self.assertEqual(api.call_args.args[1], "/api/import/health-workout")
        payload = api.call_args.args[2]
        self.assertEqual(payload["client_login"], bot.CLIENT_LOGIN)
        self.assertNotIn("client_id", payload)

    async def test_marker_only_suggests_and_duplicate_keeps_owner(self):
        text = "  Ольга:\nFitGround\n1. Тяга 40×8"
        for athlete in ("vladimir", "olga"):
            msg = await self._text(text)
            self.assertIn("Ольга · по пометке", [
                b.text for row in msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row
            ])
            self.assertNotIn("client_id", self._draft(msg))
            await self._select(msg, athlete)
            with patch.object(bot, "_api", return_value={"state": "duplicate_source", "id": 9}) as api:
                result = await self._tap(self._button(msg, "confirm:parsed"))
            request = api.call_args.args[2]
            self.assertEqual(request.get("client_id"), 87 if athlete == "olga" else None)
            self.assertEqual(request["source_text"], text)
            self.assertEqual(request["source_id"], bot._source_id("2026-11-18", text))
            markup = result.edit_message_text.call_args.kwargs["reply_markup"]
            buttons = markup.inline_keyboard
            self.assertEqual(buttons[-1][0].callback_data, f"pk:coach:{athlete}:9:2026-11-18")

    async def test_olga_marker_with_missing_card_never_falls_back_to_primary(self):
        with patch.object(bot, "OLGA_CLIENT_ID", 0), patch.object(bot, "_api") as api:
            msg = await self._text("Ольга\nFitGround")
            self.assertNotIn("client_id", self._draft(msg))
            self.assertIn("Профиль Ольги не подключён", msg.reply_text.call_args.kwargs["text"])
            await self._select(msg, "olga")
            api.assert_not_called()
            self.assertNotIn("client_id", self._draft(msg))

    async def test_package_buttons_recheck_live_owner_and_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            atlas = Path(tmp) / "atlas.db"
            ledger = Path(tmp) / "ledger.db"
            with sqlite3.connect(atlas) as db:
                db.executescript(
                    """CREATE TABLE clients(id,login,trainer_id,archived);
                    CREATE TABLE planned_sessions(id,client_id,date,status);
                    INSERT INTO planned_sessions VALUES(296,87,'2026-11-18','done'),
                                                       (295,7,'2026-11-18','done');"""
                )
                db.executemany("INSERT INTO clients VALUES(?,?,?,?)",
                               [(7, bot.CLIENT_LOGIN, 4, 0), (87, None, 4, 0)])
            with patch.object(bot, "ATLAS_DB", atlas), patch.object(bot.packages, "DB_PATH", ledger):
                conn = bot.packages.connect()
                try:
                    v = bot.packages.add_package(conn, 100, 3, "2026-11-01")
                    o = bot.packages.add_package(conn, 200, 4, "2026-11-01", athlete=bot.packages.OLGA)
                    q = SimpleNamespace(
                        message=SimpleNamespace(text_html="Превью", reply_markup=None, reply_text=AsyncMock()),
                        edit_message_text=AsyncMock(),
                    )
                    await bot._handle_package_callback(q, "pk:coach:296:2026-11-18")
                    await bot._handle_package_callback(q, "pk:coach:olga:296:2026-11-19")
                    self.assertEqual(q.message.reply_text.await_count, 2)
                    self.assertEqual(bot.packages.used_count(conn, v), 0)
                    self.assertEqual(bot.packages.used_count(conn, o), 0)
                    await bot._handle_package_callback(q, "pk:coach:olga:296:2026-11-18")
                    await bot._handle_package_callback(q, "pk:coach:olga:296:2026-11-18")
                    await bot._handle_package_callback(q, "pk:coach:295:2026-11-18")
                    self.assertEqual(bot.packages.used_count(conn, v), 1)
                    self.assertEqual(bot.packages.used_count(conn, o), 1)
                finally:
                    conn.close()

    async def test_olga_payment_requires_explicit_date_amount_and_total(self):
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = self._update(message=msg)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            bot.packages, "DB_PATH", Path(tmp) / "packages.db",
        ):
            bot.awaiting_amount.add(bot.ALLOWED_USER_ID)
            await bot.cmd_paid(update, SimpleNamespace(args=["olga", "1000"]))
            self.assertNotIn(bot.ALLOWED_USER_ID, bot.awaiting_amount)
            self.assertIn(bot.packages.OLGA_PAID_USAGE, msg.reply_text.call_args.args[0])
            with patch.object(bot, "_create_package", wraps=bot._create_package) as add:
                await bot.cmd_paid(update, SimpleNamespace(args=["olga", "2026-11-01", "1000", "4"]))
                add.assert_called_once_with(1000, 4, athlete=bot.packages.OLGA, paid_at="2026-11-01")
            conn = bot.packages.connect()
            try:
                self.assertIsNone(bot.packages.last_package(conn))
                self.assertEqual(bot.packages.last_package(conn, bot.packages.OLGA)["sessions_total"], 4)
            finally:
                conn.close()

    async def test_group_chat_cannot_create_draft(self):
        msg = SimpleNamespace(text="FitGround", reply_text=AsyncMock())
        update = self._update(message=msg)
        update.effective_chat.type = "group"
        await bot.handle_text(update, None)
        self.assertNotIn(bot.ALLOWED_USER_ID, bot.pending)


class ReleaseNoteTests(unittest.IsolatedAsyncioTestCase):
    def test_release_note_is_sent_once_per_change(self):
        with tempfile.TemporaryDirectory() as td:
            note = Path(td) / "RELEASE_NOTE"
            state = Path(td) / "release_state.json"
            with patch.object(bot, "RELEASE_NOTE_FILE", note), patch.object(bot, "RELEASE_STATE", state):
                self.assertIsNone(bot._pending_release_note())
                note.write_text("Первое обновление", encoding="utf-8")
                self.assertEqual(bot._pending_release_note(), "Первое обновление")
                bot._mark_release_sent()
                self.assertIsNone(bot._pending_release_note())
                note.write_text("Второе обновление", encoding="utf-8")
                self.assertEqual(bot._pending_release_note(), "Второе обновление")

    async def test_post_init_reports_release_once(self):
        with tempfile.TemporaryDirectory() as td:
            note = Path(td) / "RELEASE_NOTE"
            state = Path(td) / "release_state.json"
            note.write_text("Новый разбор тренировок", encoding="utf-8")

            def consume(coro, **kwargs):
                coro.close()
                return SimpleNamespace()

            app = SimpleNamespace(
                bot=SimpleNamespace(send_message=AsyncMock()), bot_data={},
            )
            with patch.object(bot, "RELEASE_NOTE_FILE", note), patch.object(bot, "RELEASE_STATE", state), \
                    patch.object(bot.asyncio, "create_task", side_effect=consume):
                await bot._post_init(app)
                await bot._post_init(app)
            self.assertEqual(app.bot.send_message.call_count, 1)
            text = app.bot.send_message.call_args.kwargs["text"]
            self.assertIn("Бот обновлён", text)
            self.assertIn("Новый разбор тренировок", text)


if __name__ == "__main__":
    unittest.main()
