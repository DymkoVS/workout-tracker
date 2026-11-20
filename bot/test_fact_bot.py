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
            for row in bot._draft_view(fact)["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn(f"w:{fact['revision']}:confirm:parsed", callbacks)
        self.assertIn(f"w:{fact['revision']}:confirm:fact", callbacks)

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

    def _update(self, **data):
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=bot.ALLOWED_USER_ID),
            effective_chat=SimpleNamespace(type="private"), **data,
        )

    async def _text(self, value, reply_to=None):
        msg = SimpleNamespace(
            text=value, reply_to_message=reply_to,
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=202)),
            date=datetime(2026, 11, 18, 12, tzinfo=timezone.utc), forward_date=None,
        )
        await bot.handle_text(self._update(message=msg), None)
        return msg

    async def _tap(self, data):
        q = SimpleNamespace(
            data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=201))),
        )
        await bot.handle_callback(self._update(callback_query=q), None)
        return q

    def _button(self, action):
        return f"w:{bot.pending[bot.ALLOWED_USER_ID]['revision']}:{action}"

    async def test_second_athlete_is_per_draft_and_never_charged_to_package(self):
        await self._text("FitGround\n1. Тяга 40×8")
        self.assertIn("Владимир", bot._preview(bot.pending[bot.ALLOWED_USER_ID]))
        old_confirm = self._button("confirm:fact")
        chosen = await self._tap(self._button("athlete"))
        self.assertIn("Ольга", chosen.edit_message_text.call_args.kwargs["text"])
        with patch.object(bot, "_api", return_value={"state": "created", "id": 9}) as api:
            stale = await self._tap(old_confirm)
            self.assertIn("старое", stale.answer.call_args.args[0])
            api.assert_not_called()
            saved = await self._tap(self._button("confirm:fact"))
            request = api.call_args.args[2]
        self.assertEqual(request["client_id"], 87)
        self.assertEqual(request["client_login"], bot.CLIENT_LOGIN)
        self.assertEqual(request["exercises"], [])
        callbacks = saved.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(callbacks[0][0].callback_data, "pk:coach:olga:9:2026-11-18")
        await self._text("FitGround\nДругая тренировка")
        self.assertIn("Владимир", bot._preview(bot.pending[bot.ALLOWED_USER_ID]))

    async def test_late_buttons_cannot_edit_or_save_new_draft(self):
        await self._text("FitGround\n1. Старый текст 40×8")
        old_actions = [self._button(action) for action in ("athlete", "confirm:fact", "cancel", "date")]
        await self._text("FitGround\nНовый текст")
        draft = bot.pending[bot.ALLOWED_USER_ID].copy()
        with patch.object(bot, "_api") as api:
            for action in old_actions + ["confirm:fact", "cancel", "gym:FitGround"]:
                await self._tap(action)
            api.assert_not_called()
        self.assertEqual(bot.pending[bot.ALLOWED_USER_ID], draft)

    async def test_corrected_date_is_bound_to_draft_and_preserves_original(self):
        original = "  FitGround\n1. Тяга 40×8  "
        await self._text(original)
        before = self._button("confirm:fact")
        await self._tap(self._button("date"))
        await self._text("31.02.2026", SimpleNamespace(message_id=201))
        self.assertEqual(bot.pending[bot.ALLOWED_USER_ID]["date"], "2026-11-18")
        reply = await self._text("02.11.2026", SimpleNamespace(message_id=202))
        self.assertIn("02.11.2026", reply.reply_text.call_args.kwargs["text"])
        with patch.object(bot, "_api", return_value={"state": "created", "id": 5}) as api:
            await self._tap(before)
            api.assert_not_called()
            saved = await self._tap(self._button("confirm:fact"))
        payload = api.call_args.args[2]
        self.assertEqual(payload["date"], "2026-11-02")
        self.assertEqual(payload["source_id"], bot._source_id("2026-11-02", original))
        self.assertEqual(payload["source_text"], original)
        self.assertNotIn("client_id", payload)
        self.assertIsNotNone(saved.edit_message_text.call_args.kwargs["reply_markup"])

    async def test_reply_to_old_date_prompt_leaves_new_draft_unchanged(self):
        await self._text("FitGround\nСтарое")
        await self._tap(self._button("date"))
        await self._text("FitGround\nНовое")
        draft = bot.pending[bot.ALLOWED_USER_ID].copy()
        await self._text("02.11.2026", SimpleNamespace(message_id=201))
        await self._text("вчера", SimpleNamespace(message_id=201, text=bot.DATE_PROMPT))
        self.assertEqual(bot.pending[bot.ALLOWED_USER_ID], draft)

    async def test_existing_session_requires_explicit_choice_and_sends_only_text(self):
        original = "FitGround\n1. Тяга 40×8"
        await self._text(original)
        await self._tap(self._button("athlete"))
        first = self._button("confirm:parsed")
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
            callback = self._button("target:32")
            preview = await self._tap(callback)
            text = preview.edit_message_text.call_args.kwargs["text"]
            self.assertIn("Ольга", text)
            self.assertIn("18.11.2026", text)
            self.assertIn("Сессия №32 · Вечером", text)
            await self._tap(callback)
            self.assertEqual(api.call_count, 1)
            approval = self._button("confirm-supplement")
            await self._tap(approval)
            await self._tap(approval)
            self.assertEqual(api.call_count, 2)
        payload = api.call_args.args[2]
        self.assertEqual(payload["target_session_id"], 32)
        self.assertEqual(payload["source_text"], original)
        self.assertEqual(payload["exercises"], [])
        self.assertTrue(payload["supplement"])

    async def test_changing_date_or_athlete_invalidates_supplement_confirmation(self):
        for change in ("athlete", "date"):
            with self.subTest(change=change):
                await self._text("Ольга\nFitGround\n1. Тяга 40×8")
                with patch.object(bot, "_api", return_value={"state": "duplicate_date", "sessions": [
                    {"id": 296, "label": "Проверка", "status": "done"},
                ]}) as api:
                    await self._tap(self._button("confirm:fact"))
                    await self._tap(self._button("target:296"))
                    old = self._button("confirm-supplement")
                    await self._tap(self._button(change))
                    if change == "date":
                        await self._text("02.11.2026", SimpleNamespace(message_id=201))
                    await self._tap(old)
                    self.assertEqual(api.call_count, 1)
                    self.assertNotIn("supplement_target", bot.pending[bot.ALLOWED_USER_ID])

    async def test_apple_health_remains_with_primary_while_olga_is_selected(self):
        await self._text("FitGround\nСиловая")
        await self._tap(self._button("athlete"))
        self.assertIn("Ольга", bot._preview(bot.pending[bot.ALLOWED_USER_ID]))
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

    async def test_leading_marker_selects_olga_source_unchanged_and_date_can_change(self):
        text = "  Ольга:\nFitGround\n1. Тяга 40×8"
        msg = await self._text(text)
        self.assertIn("<b>Ольга</b>", msg.reply_text.call_args.kwargs["text"])
        await self._tap(self._button("date"))
        await self._text("02.11.2026", SimpleNamespace(message_id=201))
        with patch.object(bot, "_api", return_value={"state": "duplicate_source", "id": 9}) as api:
            result = await self._tap(self._button("confirm:parsed"))
        request = api.call_args.args[2]
        self.assertEqual((request["client_id"], request["date"], request["source_text"]),
                         (87, "2026-11-02", text))
        self.assertEqual(request["source_id"], bot._source_id("2026-11-02", text))
        self.assertEqual(request["exercises"][0]["name"], "Тяга")
        button = result.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "pk:coach:olga:9:2026-11-02")
        late = await self._text("FitGround после тренировки Ольга прислала заметку")
        self.assertIn("<b>Владимир</b>", late.reply_text.call_args.kwargs["text"])

    async def test_olga_marker_with_missing_card_never_falls_back_to_primary(self):
        with patch.object(bot, "OLGA_CLIENT_ID", 0):
            msg = await self._text("Ольга\nFitGround")
        self.assertNotIn(bot.ALLOWED_USER_ID, bot.pending)
        self.assertIn("Профиль Ольги не подключён", msg.reply_text.call_args.args[0])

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


if __name__ == "__main__":
    unittest.main()
