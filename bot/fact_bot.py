#!/usr/bin/env python3
"""Telegram-бот fact-first записи и Apple Health → АТЛАС сверки.

Поток: переслать текст Александры → проверить дату/зал/название → один тап
«Записать». Бот сохраняет выполненную сессию и исходный текст; упражнения и
подходы не выдумывает. Дата нативного forward берётся из исходного сообщения,
для обычного текста — московская дата сообщения боту.

После записи бот спрашивает «с тренером / самостоятельно»; тренировки с тренером
списываются из оплаченного пакета (packages.py), на последней бот напоминает об
оплате. /package — статус пакета, /paid СУММА [КОЛ-ВО] — завести новый пакет.

Фоновый проход читает live Apple Health SQLite в read-only режиме, передаёт в
АТЛАС только силовые тренировки и один раз напоминает о несопоставленных.

На сервере: /opt/workout-bot/fact_bot.py
Деплой:    /Users/vladimir/Developer/workout-tracker/bot/deploy.sh
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:  # На VPS модули рядом со скриптом; в unittest репозиторий — namespace package.
    import packages
    from workout_parser import compact_set_summary, parse_workout
except ModuleNotFoundError:  # pragma: no cover - зависит только от способа запуска
    from bot import packages
    from bot.workout_parser import compact_set_summary, parse_workout

_DIR = Path(__file__).parent
load_dotenv(_DIR / ".env")

_log_handlers = [logging.StreamHandler()]
if os.getenv("WORKOUT_BOT_TEST") != "1":
    (_DIR / "logs").mkdir(exist_ok=True)
    _log_handlers.insert(0, logging.FileHandler(_DIR / "logs" / "bot.log"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger(__name__)
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_TELEGRAM_USER_ID"])
CLIENT_LOGIN = os.getenv("ATLAS_CLIENT_LOGIN", "Vladimir")
API_BASE_URL = os.getenv("ATLAS_API_BASE_URL", "http://localhost:8090").rstrip("/")
APP_URL = os.getenv("ATLAS_APP_URL", "https://atlas.dymko.ru").rstrip("/")
# Совместимость со старым .env: при деплое ключ переименовывается без смены значения.
IMPORT_API_TOKEN = os.getenv("ATLAS_IMPORT_TOKEN") or os.environ["IMPORT_API_TOKEN"]
AUTHOR_NAME = os.getenv("ATLAS_TELEGRAM_AUTHOR", "Александра (Telegram)")
MOSCOW = ZoneInfo("Europe/Moscow")
APPLE_HEALTH_DB = Path(os.getenv("APPLE_HEALTH_DB", "/opt/apple-health/data/health.db"))
HEALTH_RECONCILE_FROM = os.getenv("HEALTH_RECONCILE_FROM", "2026-09-01")
HEALTH_RECONCILE_INTERVAL_SEC = max(60, int(os.getenv("HEALTH_RECONCILE_INTERVAL_SEC", "900")))
HEALTH_REMINDER_DELAY_MIN = max(0, int(os.getenv("HEALTH_REMINDER_DELAY_MIN", "120")))
HEALTH_RECONCILE_STATE = Path(
    os.getenv("HEALTH_RECONCILE_STATE", str(_DIR / "health_reconcile_state.json"))
)
STRENGTH_TYPES = ("traditionalStrengthTraining", "functionalStrengthTraining")

# pending[telegram_user_id] = минимальный факт, ожидающий подтверждения.
pending: dict[int, dict] = {}


def _auth(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ALLOWED_USER_ID)


def _api(method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{API_BASE_URL}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {IMPORT_API_TOKEN}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise RuntimeError(f"Atlas API {exc.code}: {body}") from exc


def _api_gyms() -> list[str]:
    return _api("GET", "/api/import/gyms").get("gyms", [])


def _api_import_fact(fact: dict, include_details: bool = True) -> dict:
    exercises = []
    if include_details:
        for exercise in fact.get("parsed", {}).get("exercises", []):
            exercises.append(
                {
                    "name": exercise["name"],
                    "sets": [
                        {
                            "weight": item.get("weight"),
                            "reps": item.get("reps"),
                            "note": item.get("note", ""),
                        }
                        for item in exercise.get("sets", [])
                    ],
                }
            )
    return _api(
        "POST",
        "/api/import/fact",
        {
            "client_login": CLIENT_LOGIN,
            "date": fact["date"],
            "label": fact["title"],
            "gym": fact.get("gym") or "",
            "source_id": fact["source_id"],
            "source_system": fact.get("source_system", "telegram-bot"),
            "source_text": fact["source_text"],
            "author_name": AUTHOR_NAME,
            "exercises": exercises,
        },
    )


def _health_source_id(workout: dict) -> str:
    """Стабильный ключ HKWorkout без уточняемых метрик и имени устройства."""
    stable = "\n".join(
        str(workout.get(k) or "")
        for k in ("date", "start_time", "end_time", "activity_type")
    )
    return "apple-health:" + hashlib.sha256(stable.encode()).hexdigest()[:32]


def _read_strength_workouts() -> list[dict]:
    """Читает только силовые HKWorkout из live SQLite в read-only режиме."""
    if not APPLE_HEALTH_DB.exists():
        return []
    conn = sqlite3.connect(f"file:{APPLE_HEALTH_DB}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT date,start_time,end_time,duration_min,activity_type,
                      active_energy_kcal,heart_rate_avg,heart_rate_max,source
               FROM health_workouts
               WHERE date >= ? AND activity_type IN (?,?)
               ORDER BY date,start_time""",
            (HEALTH_RECONCILE_FROM, *STRENGTH_TYPES),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _api_import_health(workout: dict) -> dict:
    payload = {
        "client_login": CLIENT_LOGIN,
        "date": workout["date"],
        "source_id": _health_source_id(workout),
        "start_time": workout["start_time"],
        "end_time": workout["end_time"],
        "activity_type": workout["activity_type"],
        "source_name": workout.get("source") or "Apple Watch",
    }
    for key in ("duration_min", "active_energy_kcal", "heart_rate_avg", "heart_rate_max"):
        if workout.get(key) is not None:
            payload[key] = workout[key]
    return _api("POST", "/api/import/health-workout", payload)


def _load_reconcile_state() -> dict:
    try:
        data = json.loads(HEALTH_RECONCILE_STATE.read_text())
        if isinstance(data, dict) and isinstance(data.get("notified"), dict):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"notified": {}}


def _save_reconcile_state(state: dict) -> None:
    HEALTH_RECONCILE_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = HEALTH_RECONCILE_STATE.with_suffix(HEALTH_RECONCILE_STATE.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(HEALTH_RECONCILE_STATE)


def _workout_ended_at(workout: dict) -> datetime | None:
    try:
        start = datetime.strptime(
            f"{workout['date']} {workout['start_time']}", "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=MOSCOW)
        end = datetime.strptime(
            f"{workout['date']} {workout['end_time']}", "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=MOSCOW)
        if end < start:  # редкая тренировка через полночь
            end += timedelta(days=1)
        return end
    except (KeyError, TypeError, ValueError):
        return None


def _reminder_due(workout: dict, now: datetime | None = None) -> bool:
    ended = _workout_ended_at(workout)
    if ended is None:
        return False
    now = now or datetime.now(MOSCOW)
    if now.tzinfo is None:
        now = now.replace(tzinfo=MOSCOW)
    return now >= ended + timedelta(minutes=HEALTH_REMINDER_DELAY_MIN)


def _health_reminder_text(workout: dict, state: str) -> str:
    duration = workout.get("duration_min")
    duration_text = f", {round(duration)} мин" if duration is not None else ""
    when = f"{_fmt_date(workout['date'])}, {workout['start_time'][:5]}–{workout['end_time'][:5]}"
    if state == "ambiguous_date":
        return (
            f"⌚ Apple Watch записал силовую ({when}{duration_text}), но в Atlas на эту дату "
            "несколько выполненных тренировок. Автоматически выбирать одну небезопасно."
        )
    if state == "session_already_linked":
        return (
            f"⌚ Нашёл вторую силовую Apple Watch ({when}{duration_text}) для уже связанной "
            "тренировки Atlas. Нужна ручная проверка."
        )
    return (
        f"⌚ Apple Watch записал силовую ({when}{duration_text}), но в Atlas тренировки пока нет.\n\n"
        "Перешли сюда сообщение Александры — я сохраню факт и при следующей сверке привяжу часы."
    )


async def reconcile_health_once(application: Application, now: datetime | None = None) -> dict:
    """Один идемпотентный проход Apple Health → Atlas + одноразовые напоминания."""
    workouts = await asyncio.to_thread(_read_strength_workouts)
    state = _load_reconcile_state()
    notified = state["notified"]
    stats = {"seen": len(workouts), "matched": 0, "missing": 0, "notified": 0}
    dirty = False
    for workout in workouts:
        source_id = _health_source_id(workout)
        try:
            result = await asyncio.to_thread(_api_import_health, workout)
        except Exception:
            log.exception("Apple Health → Atlas reconcile error for %s", source_id)
            continue
        result_state = result.get("state")
        if result_state in ("matched", "updated"):
            stats["matched"] += 1
            continue
        if result_state not in ("missing_session", "ambiguous_date", "session_already_linked"):
            log.warning("unknown health reconcile state %r for %s", result_state, source_id)
            continue
        stats["missing"] += 1
        if source_id in notified or not _reminder_due(workout, now):
            continue
        await application.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=_health_reminder_text(workout, result_state),
        )
        notified[source_id] = datetime.now(timezone.utc).isoformat()
        dirty = True
        stats["notified"] += 1
    if dirty:
        await asyncio.to_thread(_save_reconcile_state, state)
    return stats


async def _health_reconcile_loop(application: Application) -> None:
    while True:
        try:
            stats = await reconcile_health_once(application)
            log.info("health reconcile: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("health reconcile loop error")
        await asyncio.sleep(HEALTH_RECONCILE_INTERVAL_SEC)


async def _post_init(application: Application) -> None:
    try:  # показать постоянное меню без /start
        if getattr(application, "bot", None) is None:
            raise LookupError("no bot")
        await application.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text="Обновил бота: внизу кнопки «📦 Пакет» и «💳 Оплатил».",
            reply_markup=MENU_KB,
        )
    except LookupError:
        pass
    except Exception:
        log.exception("menu push failed")
    # post_init вызывается до Application.start(), поэтому PTB create_task здесь
    # предупреждает, что не сможет дождаться задачи. Храним asyncio-задачу сами
    # и явно завершаем её в post_shutdown.
    application.bot_data["health_reconcile_task"] = asyncio.create_task(
        _health_reconcile_loop(application), name="health-reconcile"
    )


async def _post_shutdown(application: Application) -> None:
    task = application.bot_data.pop("health_reconcile_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _message_date(message: Message) -> str:
    """Дата исходного forward; иначе дата получения сообщения, в Москве."""
    dt = getattr(message, "forward_date", None) or message.date or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MOSCOW).strftime("%Y-%m-%d")


def _source_id(date: str, text: str) -> str:
    digest = hashlib.sha256(f"{date}\n{text.strip()}".encode()).hexdigest()[:32]
    return f"{date}:{digest}"


def _detect_gym(text: str) -> str | None:
    s = text.casefold().replace("ё", "е")
    if re.search(r"\b(?:fit\s*ground|фит\s*граунд|фитг?раунд|фит)\b", s):
        return "FitGround"
    if re.search(r"\b(?:top\s*gym|топ\s*джим|топ)\b", s):
        return "TopGym"
    return None


def _classify_title(text: str) -> str:
    """Грубая классификация без AI; детали остаются в исходном комментарии."""
    s = " ".join(text.casefold().replace("ё", "е").split())
    if re.search(r"full\s*body|фул+\s*бод[иy]|фулбод[иy]|все\s+тело", s):
        base = "Full Body"
    elif "груд" in s and "дельт" in s:
        base = "Грудь/дельты"
    elif "спин" in s and "биц" in s:
        base = "Спина/бицепс"
    elif "квадр" in s or "голен" in s or re.search(r"\bног[аи]?\b", s):
        base = "Квадры/голень"
    else:
        first = next((line.strip(" -–—\t") for line in text.splitlines() if line.strip()), "")
        first = re.sub(r"^[^\wА-Яа-я]+", "", first).strip()
        base = first[:80] if 3 <= len(first) <= 80 else "Тренировка"

    qualifiers = []
    if "самостоят" in s and "самостоят" not in base.casefold():
        qualifiers.append("самостоятельная")
    if "после отпуска" in s and "после отпуска" not in base.casefold():
        qualifiers.append("после отпуска")
    if re.search(r"супер\s*(?:сет|сери)", s) and "супер" not in base.casefold():
        qualifiers.append("суперсерии")
    return base + (" · " + " · ".join(qualifiers) if qualifiers else "")


def _fmt_date(iso: str) -> str:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        return f"{d.strftime('%d.%m.%Y')} ({weekdays[d.weekday()]})"
    except (TypeError, ValueError):
        return str(iso)


def _preview(fact: dict) -> str:
    parsed = fact.get("parsed") or {}
    exercises = parsed.get("exercises") or []
    if exercises:
        set_count = sum(len(exercise.get("sets", [])) for exercise in exercises)
        details = [
            f"🧩 <b>Парсер:</b> {len(exercises)} упражнений, {set_count} подходов",
        ]
        if parsed.get("estimated_sets"):
            details.append(
                f"≈ {parsed['estimated_sets']} подходов содержат диапазон; "
                "для цифр взята нижняя граница"
            )
        details.append("")
        for index, exercise in enumerate(exercises[:12], 1):
            summary = compact_set_summary(exercise.get("sets", []))
            details.append(
                f"{index}. <b>{html.escape(exercise['name'])}</b> — {html.escape(summary)}"
            )
        warnings = parsed.get("warnings") or []
        if warnings:
            details.extend(
                [
                    "",
                    f"⚠️ Не уверен в {len(warnings)} фрагм.: они не попадут в подходы, "
                    "но останутся в исходном тексте.",
                ]
            )
        details.extend(
            [
                "",
                "Исходное сообщение тоже сохраню. Если разбор выглядит верно — "
                "записывай с упражнениями; иначе сохрани только факт.",
            ]
        )
        source_block = details
    else:
        source = fact["source_text"]
        if len(source) > 1200:
            source = source[:1200].rstrip() + "…"
        source_block = [
            "Парсер не нашёл достаточно уверенных подходов. Сохраню факт и исходный текст.",
            "",
            f"<pre>{html.escape(source)}</pre>",
        ]
    return "\n".join(
        [
            f"📌 <b>{html.escape(fact['title'])}</b>",
            f"📅 {_fmt_date(fact['date'])}",
            f"🏋 {html.escape(fact.get('gym') or 'зал не указан')}",
            "",
            *source_block,
        ]
    )


def _confirm_kb(fact: dict) -> InlineKeyboardMarkup:
    if fact.get("parsed", {}).get("exercises"):
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ С упражнениями", callback_data="confirm:parsed")],
                [
                    InlineKeyboardButton("📌 Только факт", callback_data="confirm:fact"),
                    InlineKeyboardButton("❌ Отмена", callback_data="cancel"),
                ],
            ]
        )
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Записать факт", callback_data="confirm:fact"),
            InlineKeyboardButton("❌ Отмена", callback_data="cancel"),
        ]]
    )


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    await update.message.reply_text(
        "Перешли сюда сообщение Александры с тренировкой. Я возьму дату исходного "
        "сообщения, разберу упражнения и покажу превью. Ты выберешь: сохранить "
        "разбор или только факт с исходным текстом.\n\n"
        "Для обычного скопированного текста используется сегодняшняя московская дата.\n"
        "/cancel — отменить текущую запись\n"
        "/package — оплаченные тренировки с тренером\n"
        "/paid СУММА [КОЛ-ВО] — завести новый пакет оплаты\n\n"
        "Команды помнить не нужно: внизу кнопки «Пакет» и «Оплатил».",
        reply_markup=MENU_KB,
    )


async def cmd_cancel(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    pending.pop(update.effective_user.id, None)
    await update.message.reply_text("Отменено.")


def _pk_kb(session_id, date: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("👤 С тренером", callback_data=f"pk:coach:{session_id}:{date}"),
        InlineKeyboardButton("🏃 Самостоятельно", callback_data=f"pk:self:{session_id}:{date}"),
    ]


def _package_reply(result: dict, conn) -> str:
    state = result["state"]
    if state == "no_package":
        return (
            "⚠️ Открытого пакета оплат нет — тренировка в счётчик не попала.\n"
            "Завести пакет: /paid СУММА [КОЛ-ВО]"
        )
    n, total = result["used"], result["total"]
    if state == "already":
        return f"ℹ️ Уже учтена в пакете: {n} из {total}."
    text = f"📦 Тренировка с тренером: <b>{n} из {total}</b>, осталось {total - n}."
    if result["closed"]:
        text += f"\n\n🏁 Это была последняя тренировка пакета.\n\n{packages.payment_text(conn)}"
    elif n == total - 1:
        text += "\n⚠️ Следующая — последняя в пакете."
    return text


BTN_PACKAGE = "📦 Пакет"
BTN_PAID = "💳 Оплатил"
MENU_KB = ReplyKeyboardMarkup(
    [[BTN_PACKAGE, BTN_PAID]], resize_keyboard=True, is_persistent=True
)
awaiting_amount: set[int] = set()


def _create_package(amount: int, total: int = 10) -> str:
    conn = packages.connect()
    try:
        paid_at = datetime.now(MOSCOW).strftime("%Y-%m-%d %H:%M")
        packages.add_package(conn, amount, total, paid_at)
        return "✅ Пакет заведён.\n\n" + packages.status_text(conn, _fmt_date)
    finally:
        conn.close()


async def cmd_package(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    conn = packages.connect()
    try:
        text = packages.status_text(conn, _fmt_date)
    finally:
        conn.close()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=MENU_KB)


async def _ask_paid(send) -> None:
    """Предлагает завести пакет: «как в прошлый раз» одним тапом или другая сумма."""
    conn = packages.connect()
    try:
        last = packages.last_package(conn)
    finally:
        conn.close()
    if last is None:
        await send("Сколько оплатил? Напиши сумму числом, например 27500.")
        return
    rows = [
        [InlineKeyboardButton(
            f"✅ {packages.fmt_money(last['amount'])} · {last['sessions_total']} трен.",
            callback_data="pay:same",
        )],
        [
            InlineKeyboardButton("✏️ Другая сумма", callback_data="pay:other"),
            InlineKeyboardButton("❌ Отмена", callback_data="cancel"),
        ],
    ]
    await send("💳 Завести новый пакет оплаты?", reply_markup=InlineKeyboardMarkup(rows))


async def cmd_paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    args = context.args or []
    if not args:
        await _ask_paid(update.message.reply_text)
        return
    try:
        amount = int(args[0].replace(" ", ""))
        total = int(args[1]) if len(args) > 1 else 10
        if amount <= 0 or total <= 0:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text("Формат: /paid СУММА [КОЛ-ВО], например /paid 27500 10")
        return
    await update.message.reply_text(
        _create_package(amount, total), parse_mode="HTML", reply_markup=MENU_KB
    )


async def handle_menu(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    if update.message.text == BTN_PACKAGE:
        await cmd_package(update, _)
    else:
        await _ask_paid(update.message.reply_text)


async def handle_text(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        await update.message.reply_text("⛔ Доступ запрещён.")
        return

    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    if uid in awaiting_amount:
        awaiting_amount.discard(uid)
        if re.fullmatch(r"\d[\d\s]{2,8}", text) and int(text.replace(" ", "")) > 0:
            await update.message.reply_text(
                _create_package(int(text.replace(" ", ""))), parse_mode="HTML", reply_markup=MENU_KB
            )
            return
    fact = {
        "date": _message_date(update.message),
        "title": _classify_title(text),
        "gym": _detect_gym(text),
        "source_text": text,
        "parsed": parse_workout(text),
    }
    fact["source_id"] = _source_id(fact["date"], text)
    pending[uid] = fact

    if not fact["gym"]:
        try:
            gyms = await asyncio.to_thread(_api_gyms)
        except Exception:
            log.exception("gym list error")
            gyms = ["TopGym", "FitGround"]
        rows = [[InlineKeyboardButton(g, callback_data="gym:" + g)] for g in gyms]
        rows.append([InlineKeyboardButton("— без зала", callback_data="gym:")])
        await update.message.reply_text(
            _preview(fact) + "\n\n🏋 <b>В каком зале была тренировка?</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    await update.message.reply_text(
        _preview(fact), parse_mode="HTML", reply_markup=_confirm_kb(fact)
    )


async def _handle_package_callback(q, action: str) -> None:
    try:
        _, kind, session_id, date = action.split(":", 3)
    except ValueError:
        return
    conn = packages.connect()
    try:
        if kind == "coach":
            result = packages.record_session(conn, session_id, date)
            note = _package_reply(result, conn)
        else:
            row = conn.execute(
                "SELECT 1 FROM package_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            note = (
                "ℹ️ Эта тренировка уже учтена в пакете с тренером."
                if row else "🏃 Самостоятельная — в пакет не идёт."
            )
    finally:
        conn.close()
    rows = list(q.message.reply_markup.inline_keyboard[:1]) if q.message.reply_markup else []
    if kind == "coach" and result.get("closed") and result["state"] == "recorded":
        rows.append([InlineKeyboardButton("💳 Оплатил — завести пакет", callback_data="pay:ask")])
    try:
        await q.edit_message_text(
            q.message.text_html.replace("\n\n👤 Это была тренировка с тренером?", "")
            + "\n\n" + note,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        )
    except Exception:
        log.exception("package Telegram edit failed (session %s)", session_id)


async def handle_callback(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    action = q.data

    if action.startswith("gym:"):
        fact = pending.get(uid)
        if not fact:
            await q.edit_message_text("Нет данных. Перешли сообщение заново.")
            return
        fact["gym"] = action[len("gym:"):] or None
        await q.edit_message_text(
            _preview(fact), parse_mode="HTML", reply_markup=_confirm_kb(fact)
        )
        return

    if action in ("pay:ask", "pay:same", "pay:other"):
        if action == "pay:ask":
            await _ask_paid(q.message.reply_text)
        elif action == "pay:other":
            awaiting_amount.add(uid)
            await q.edit_message_text("Напиши сумму числом, например 27500.")
        else:
            conn = packages.connect()
            try:
                last = packages.last_package(conn)
            finally:
                conn.close()
            if last is None:
                awaiting_amount.add(uid)
                await q.edit_message_text("Напиши сумму числом, например 27500.")
            else:
                await q.edit_message_text(
                    _create_package(last["amount"], last["sessions_total"]), parse_mode="HTML"
                )
        return

    if action.startswith("pk:"):
        await _handle_package_callback(q, action)
        return

    if action == "cancel":
        pending.pop(uid, None)
        awaiting_amount.discard(uid)
        await q.edit_message_text("❌ Отменено.")
        return

    if action not in ("confirm", "confirm:parsed", "confirm:fact"):
        return
    fact = pending.get(uid)
    if not fact:
        await q.edit_message_text("Нет данных. Перешли сообщение заново.")
        return

    include_details = action in ("confirm", "confirm:parsed")
    await q.edit_message_text(
        "⏳ Сохраняю тренировку с упражнениями в Atlas..."
        if include_details else "⏳ Сохраняю факт тренировки в Atlas..."
    )
    try:
        result = await asyncio.to_thread(_api_import_fact, fact, include_details)
    except Exception as exc:
        log.exception("Atlas import error")
        await q.edit_message_text(
            f"❌ Atlas не сохранил тренировку: {html.escape(str(exc))}", parse_mode="HTML"
        )
        return

    pending.pop(uid, None)
    session_id = result.get("id")
    state = result.get("state")
    imported_slots = result.get("slots", 0)
    imported_sets = result.get("sets", 0)
    details_text = (
        f" Распознано: {imported_slots} упражнений, {imported_sets} подходов."
        if imported_slots
        else ""
    )
    kb_rows = [[InlineKeyboardButton("↗ Открыть в Atlas", url=f"{APP_URL}/me/sessions/{session_id}")]]
    if session_id is not None and state not in ("duplicate_date", "duplicate_source"):
        message_suffix = "\n\n👤 Это была тренировка с тренером?"
        kb_rows.append(_pk_kb(session_id, fact["date"]))
    else:
        message_suffix = ""
    open_kb = InlineKeyboardMarkup(kb_rows)
    if state == "duplicate_date":
        message = f"ℹ️ На {_fmt_date(fact['date'])} тренировка уже есть. Дубликат не создавал."
    elif state == "duplicate_source":
        message = (
            f"ℹ️ Это сообщение уже было записано за {_fmt_date(fact['date'])}."
            + details_text
        )
    elif state == "completed_plan":
        message = (
            f"✅ Плановая тренировка отмечена выполненной за {_fmt_date(fact['date'])}; "
            "текст сохранён." + details_text
        )
    else:
        message = (
            f"✅ <b>{html.escape(fact['title'])}</b> — записана за {_fmt_date(fact['date'])}."
            + details_text
        )
    try:
        await q.edit_message_text(message + message_suffix, parse_mode="HTML", reply_markup=open_kb)
    except Exception:
        log.exception("post-save Telegram edit failed (Atlas session %s already saved)", session_id)


def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(15)
        .read_timeout(20)
        .write_timeout(20)
        .pool_timeout(20)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("package", cmd_package))
    app.add_handler(CommandHandler("paid", cmd_paid))
    app.add_handler(
        MessageHandler(filters.Regex(f"^({BTN_PACKAGE}|{BTN_PAID})$"), handle_menu)
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(handle_callback))
    log.info("workout-bot started: fact-first Atlas mode")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
