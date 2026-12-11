#!/usr/bin/env python3
"""Telegram-бот fact-first записи и Apple Health → АТЛАС сверки.

Поток: переслать текст Александры → выбрать спортсмена → проверить дату и зал →
«Записать». Бот сохраняет выполненную сессию и исходный текст; упражнения и
подходы не выдумывает. Дата нативного forward берётся из исходного сообщения,
для обычного текста — московская дата сообщения боту.

После записи бот спрашивает «с тренером / самостоятельно»; тренировки с тренером
списываются из оплаченного пакета (packages.py), на последней бот напоминает об
оплате. /package — статус пакета, /paid СУММА [КОЛ-ВО] — завести новый пакет.

Фоновый проход читает live Apple Health SQLite в read-only режиме, передаёт в
АТЛАС только силовые тренировки и один раз напоминает о несопоставленных.

На сервере: /opt/workout-bot/fact_bot.py
Деплой:    bash bot/deploy.sh из каталога рабочей ветки
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    ForceReply,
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
    from exercise_catalog import load_known_exercises
    from workout_parser import compact_set_summary, parse_workout, split_athlete_marker
except ModuleNotFoundError:  # pragma: no cover - зависит только от способа запуска
    from bot import packages
    from bot.exercise_catalog import load_known_exercises
    from bot.workout_parser import compact_set_summary, parse_workout, split_athlete_marker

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
# This login stays the owner for HealthKit and the anchor for the trainer's roster.
CLIENT_LOGIN = os.getenv("ATLAS_CLIENT_LOGIN", "Vladimir")
OLGA_CLIENT_ID = int(os.getenv("ATLAS_OLGA_CLIENT_ID") or "0")
if OLGA_CLIENT_ID < 0:
    raise ValueError("ATLAS_OLGA_CLIENT_ID must be a positive Atlas client ID")
API_BASE_URL = os.getenv("ATLAS_API_BASE_URL", "http://localhost:8090").rstrip("/")
ATLAS_DB = Path(os.getenv("ATLAS_DB", "/opt/atlas/data/coach.db"))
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
# Пользовательский текст обновления и отметка об уже отправленном.
RELEASE_NOTE_FILE = _DIR / "RELEASE_NOTE"
RELEASE_STATE = Path(os.getenv("WORKOUT_BOT_RELEASE_STATE", str(_DIR / "release_state.json")))
STRENGTH_TYPES = ("traditionalStrengthTraining", "functionalStrengthTraining")

# Ключ черновика — (пользователь, исходное сообщение Telegram).
pending: dict[tuple[int, int], dict] = {}


def _auth(update: Update) -> bool:
    return bool(
        update.effective_user and update.effective_user.id == ALLOWED_USER_ID
        and update.effective_chat and update.effective_chat.type == "private"
    )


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


def _known_exercises() -> set[str]:
    return load_known_exercises(ATLAS_DB)


def _api_import_fact(
    fact: dict, include_details: bool = True, *, target_session_id: int = 0, supplement: bool = False,
) -> dict:
    exercises = []
    if include_details and not supplement:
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
            **({"client_id": fact["client_id"]} if fact.get("client_id") else {}),
            **({"target_session_id": target_session_id, "supplement": supplement}
               if target_session_id else {}),
            "date": fact["date"],
            "label": fact["title"],
            "gym": fact.get("gym") or "",
            "source_id": fact["source_id"],
            "source_system": fact.get("source_system", "telegram-bot"),
            "source_text": fact["source_text"],
            "explicit_actions": True,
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


def _release_note() -> str:
    try:
        return RELEASE_NOTE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _release_digest(note: str) -> str:
    return hashlib.sha256(note.encode()).hexdigest()[:16]


def _pending_release_note() -> str | None:
    """Возвращает текст обновления, если он ещё не отправлялся."""
    note = _release_note()
    if not note:
        return None
    try:
        state = json.loads(RELEASE_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        state = {}
    if isinstance(state, dict) and state.get("note_sha") == _release_digest(note):
        return None
    return note


def _mark_release_sent() -> None:
    note = _release_note()
    if not note:
        return
    RELEASE_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RELEASE_STATE.with_suffix(RELEASE_STATE.suffix + ".tmp")
    tmp.write_text(
        json.dumps(
            {"note_sha": _release_digest(note), "sent_at": datetime.now(timezone.utc).isoformat()},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(tmp, 0o600)
    tmp.replace(RELEASE_STATE)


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
    note = _pending_release_note()
    if note:
        try:
            if getattr(application, "bot", None) is None:
                raise LookupError("no bot")
            await application.bot.send_message(
                chat_id=ALLOWED_USER_ID,
                text=f"🔄 <b>Бот обновлён.</b>\n\n{html.escape(note)}",
                parse_mode="HTML",
                reply_markup=MENU_KB,
            )
            _mark_release_sent()
        except LookupError:
            pass
        except Exception:
            log.exception("release note push failed")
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


def _previous_gym(fact: dict) -> tuple[str, str] | None:
    """Зал последней выполненной тренировки спортсмена до даты факта.

    Читает SQLite АТЛАСА только на чтение; ошибки БД обрабатывает вызывающий.
    """
    client_id = fact.get("client_id") or 0
    uri = ATLAS_DB.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        if not client_id:
            row = db.execute("SELECT id FROM clients WHERE login=?", (CLIENT_LOGIN,)).fetchone()
            client_id = row[0] if row else 0
        if not client_id:
            return None
        row = db.execute(
            """SELECT g.name, s.date FROM planned_sessions s
               JOIN gyms g ON g.id = s.gym_id
               WHERE s.client_id = ? AND s.status = 'done' AND s.date < ?
               ORDER BY s.date DESC, s.id DESC LIMIT 1""",
            (client_id, fact["date"]),
        ).fetchone()
    return (row[0], row[1]) if row else None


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


def _plural(count: int, one: str, few: str, many: str) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def _fmt_date(iso: str) -> str:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        return f"{d.strftime('%d.%m.%Y')} ({weekdays[d.weekday()]})"
    except (TypeError, ValueError):
        return str(iso)


def _athlete_name(fact: dict) -> str:
    return "Ольга" if fact.get("client_id") else "Владимир"


def _preview(fact: dict) -> str:
    parsed = fact.get("parsed") or {}
    exercises = parsed.get("exercises") or []
    source_block = []
    if exercises:
        set_count = sum(len(exercise["sets"]) for exercise in exercises)
        source_block.append(f"🧩 <b>Парсер:</b> {len(exercises)} упражнений, {set_count} подходов")
        for index, exercise in enumerate(exercises[:8], 1):
            summary = compact_set_summary(exercise.get("sets", []))[:100]
            source_block.append(
                f"{index}. <b>{html.escape(exercise['name'][:160])}</b> — {html.escape(summary)}"
            )
        if len(exercises) > 8:
            source_block.append(f"Ещё упражнений: {len(exercises) - 8}.")
        if parsed.get("estimated_sets"):
            source_block.append(
                "≈ Часть подходов записана по правилу: диапазоны — нижней границей, "
                "«до отказа» и нестандартные единицы — без точного числа; подробности в заметках."
            )
    else:
        source_block.append("Уверенных подходов нет. Можно сохранить тренировку с исходным текстом.")

    text_only = parsed.get("text_only", [])
    if text_only:
        source_block.extend((
            "",
            f"⚠️ <b>Не разобрано: {len(text_only)} "
            f"{_plural(len(text_only), 'строка', 'строки', 'строк')}</b> — "
            "в подходы не попадут, останутся в исходном тексте:",
        ))
        for line in text_only[:6]:
            source_block.append(f"<pre>{html.escape(line[:160] + ('…' if len(line) > 160 else ''))}</pre>")
        if len(text_only) > 6:
            source_block.append(f"…и ещё {len(text_only) - 6}.")
    source_block.extend(("", "Полный исходный текст сохранится в АТЛАСЕ."))
    return "\n".join(
        [
            f"📌 <b>{html.escape(fact['title'])}</b>",
            f"👤 <b>{_athlete_name(fact)}</b>",
            f"📅 <b>{_fmt_date(fact['date'])}</b>",
            f"🏋 {html.escape(fact.get('gym') or 'зал не указан')}",
            "",
            *source_block,
        ]
    )


def _draft_view(fact: dict) -> dict:
    # Each rendered keyboard is usable only until the next action on this draft.
    revision = secrets.token_urlsafe(8)
    fact["revision"] = revision

    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(label, callback_data=f"w:{revision}:{action}")

    if "client_id" not in fact:
        text = "Чья это тренировка?"
        rows = [[button("Владимир", "athlete:vladimir")]]
        if OLGA_CLIENT_ID:
            label = "Ольга · по пометке" if fact["marked_olga"] else "Ольга"
            rows[0].append(button(label, "athlete:olga"))
        elif fact["marked_olga"]:
            text += "\nПрофиль Ольги не подключён."
        # Короткий контекст отличает два открытых одновременно сообщения.
        text += f"\n\n{html.escape(fact['title'])} · {_fmt_date(fact['date'])}"
        rows.append([button("Отмена", "cancel")])
        return {"text": text, "parse_mode": "HTML", "reply_markup": InlineKeyboardMarkup(rows)}

    if fact.get("partial_confirm"):
        text_only = fact["parsed"].get("text_only") or []
        lines = [
            f"<pre>{html.escape(line[:160] + ('…' if len(line) > 160 else ''))}</pre>"
            for line in text_only[:8]
        ]
        if len(text_only) > 8:
            lines.append(f"…и ещё {len(text_only) - 8}.")
        text = "\n".join([
            f"⚠️ <b>Разобрано не всё: {len(text_only)} "
            f"{_plural(len(text_only), 'строка', 'строки', 'строк')}</b>",
            "Эти строки не станут подходами, но сохранятся в исходном тексте дословно:",
            *lines,
            "",
            "Сохранить тренировку с частичным разбором?",
        ])
        rows = [
            [button("✅ Да, сохранить частично", "confirm-partial")],
            [button("↩️ Вернуться к разбору", "back")],
            [button("❌ Отмена", "cancel")],
        ]
        return {"text": text, "parse_mode": "HTML", "reply_markup": InlineKeyboardMarkup(rows)}

    text = _preview(fact)
    rows = []
    choices = fact.get("choices")
    selected = fact.get("supplement_target")
    if selected:
        label = html.escape(selected["label"][:80] or "Тренировка")
        text = (
            f"Подтверди добавление исходного текста.\n\n"
            f"👤 <b>{_athlete_name(fact)}</b>\n"
            f"📅 <b>{_fmt_date(fact['date'])}</b>\n"
            f"🎯 <b>Сессия №{selected['id']} · {label}</b>\n\n"
            "Текст станет отдельным комментарием. Подходы сохранятся."
        )
        rows.append([button("✅ Подтвердить добавление текста", "confirm-supplement")])
        rows.append([button("Выбрать сессию заново", "change-target")])
    elif choices:
        supplement = fact["choice_state"] == "duplicate_date"
        text += (
            "\n\nНа эту дату уже есть выполненная тренировка. Выбери, куда добавить "
            "исходный текст. Затем проверь спортсмена, дату и сессию."
            if supplement else "\n\nНа эту дату есть план. Подтверди, какой план отметить выполненным."
        )
        for session in choices:
            label = session["label"][:42] or "Тренировка"
            action = "Выбрать" if supplement else "Завершить"
            rows.append([button(f"{action} №{session['id']} · {label}", f"target:{session['id']}")])
    elif fact.get("gyms") is not None:
        if fact.get("gym_hint"):
            text += "\n\n" + fact["gym_hint"]
        text += "\n\n🏋 <b>В каком зале была тренировка?</b>"
        rows.extend([button(gym, f"gym:{index}")] for index, gym in enumerate(fact["gyms"]))
        rows.append([button("— без зала", "gym:none")])
    else:
        if fact["parsed"].get("exercises"):
            unparsed = len(fact["parsed"].get("text_only") or [])
            label = (
                f"⚠️ Сохранить частично · не разобрано {unparsed}"
                if unparsed else "✅ Сохранить с разобранными подходами"
            )
            rows.append([button(label, "confirm:parsed")])
        rows.append([button("📌 Сохранить только факт и текст", "confirm:fact")])
    settings = [button("📅 Изменить дату", "date")]
    if "gyms" not in fact:
        settings.append(button("Изменить зал", "choose-gym"))
    if OLGA_CLIENT_ID:
        settings.insert(0, button("Сменить спортсмена", "athlete"))
    rows.extend((settings, [button("❌ Отмена", "cancel")]))
    return {"text": text, "parse_mode": "HTML", "reply_markup": InlineKeyboardMarkup(rows)}


def _clear_choices(fact: dict) -> None:
    fact.pop("choices", None)
    fact.pop("choice_state", None)
    fact.pop("supplement_target", None)
    fact.pop("partial_confirm", None)
    fact.pop("gym_hint", None)


DATE_PROMPT = "Ответь на это сообщение датой в формате ДД.ММ.ГГГГ."
DATE_RETRY = "Укажи прошедшую или сегодняшнюю дату в формате ДД.ММ.ГГГГ."


async def _choose_gym(fact: dict) -> None:
    try:
        fact["gyms"] = await asyncio.to_thread(_api_gyms)
    except Exception:
        log.exception("gym list error")
        fact["gyms"] = ["TopGym", "FitGround"]


async def _ask_gym(fact: dict) -> None:
    """Зал подтверждается всегда: слово в тексте — только догадка.

    Подсказка показывает, что было в тексте и где была предыдущая тренировка,
    чтобы выбор был осознанным, а не повторением ошибки тренера.
    """
    previous = None
    try:
        previous = await asyncio.to_thread(_previous_gym, fact)
    except sqlite3.Error:
        log.debug("previous gym lookup failed", exc_info=True)
    # Возвращаемся к догадке из текста: подтверждение относится к текущему выбору.
    fact["gym"] = fact.get("detected_gym", fact.get("gym"))
    gym = fact["gym"]
    if gym:
        hint = f"В тексте указан <b>{html.escape(gym)}</b>"
        if previous:
            hint += (f", предыдущая тренировка — <b>{html.escape(previous[0])}</b>"
                     f" · {_fmt_date(previous[1])}")
        fact["gym_hint"] = hint + ". Подтверди зал."
    elif previous:
        fact["gym_hint"] = (
            f"В тексте зал не указан. Предыдущая тренировка — "
            f"<b>{html.escape(previous[0])}</b> · {_fmt_date(previous[1])}."
        )
    else:
        fact.pop("gym_hint", None)
    await _choose_gym(fact)


async def _ask_date(message: Message, fact: dict, text: str) -> None:
    prompt = await message.reply_text(text, reply_markup=ForceReply())
    fact["date_prompt"] = prompt.message_id


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    await update.message.reply_text(
        "Перешли сообщение Александры и выбери спортсмена. Затем проверь дату, "
        "зал и разбор перед сохранением. Пометка «Ольга» подскажет выбор. "
        "Дата скопированного текста — сегодня по Москве.\n\n"
        "/cancel — отменить текущую запись\n"
        "/package — оплаченные тренировки Владимира\n"
        "/package olga — оплаченные тренировки Ольги\n"
        "/paid СУММА [КОЛ-ВО] — завести пакет Владимира\n"
        f"{packages.OLGA_PAID_USAGE} — занести фактическую оплату Ольги.",
        reply_markup=MENU_KB,
    )


async def cmd_cancel(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    uid = update.effective_user.id
    key = next((key for key in reversed(pending) if key[0] == uid), None)
    if key is not None and not pending[key].get("saving"):
        del pending[key]
        await update.message.reply_text("Последний черновик отменён.")
    else:
        await update.message.reply_text("Нет черновика, который можно отменить.")


def _pk_kb(session_id, date: str, athlete: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("👤 С тренером", callback_data=f"pk:coach:{athlete}:{session_id}:{date}"),
        InlineKeyboardButton("🏃 Самостоятельно", callback_data=f"pk:self:{athlete}:{session_id}:{date}"),
    ]


def _package_reply(result: dict, conn, athlete: str) -> str:
    state = result["state"]
    if state == "owner_conflict":
        return "⚠️ В списании указан другой спортсмен. Счётчики сохранены."
    if state == "no_package":
        guidance = (packages.OLGA_PAID_USAGE if athlete == packages.OLGA
                    else "/paid СУММА [КОЛ-ВО]")
        return (
            "⚠️ На дату тренировки нет подходящего открытого пакета. Списания нет.\n"
            f"Завести пакет по фактической оплате: {guidance}"
        )
    n, total = result["used"], result["total"]
    if state == "already":
        return f"ℹ️ Уже учтена в пакете: {n} из {total}."
    owner = "Ольга" if athlete == packages.OLGA else "Владимир"
    text = f"📦 {owner} · тренировка с тренером: <b>{n} из {total}</b>, осталось {total - n}."
    if result["closed"]:
        text += "\n\n🏁 Это была последняя тренировка пакета."
        if athlete == packages.VLADIMIR:
            text += f"\n\n{packages.payment_text(conn)}"
    elif n == total - 1:
        text += "\n⚠️ Следующая — последняя в пакете."
    return text


BTN_PACKAGE = "📦 Пакет"
BTN_PAID = "💳 Оплатил"
BTN_OLGA_PACKAGE = "📦 Пакет Ольги"
MENU_KB = ReplyKeyboardMarkup(
    [[BTN_PACKAGE, BTN_PAID]] + ([[BTN_OLGA_PACKAGE]] if OLGA_CLIENT_ID else []),
    resize_keyboard=True, is_persistent=True,
)
awaiting_amount: set[int] = set()


def _create_package(
    amount: int, total: int, *, athlete: str = packages.VLADIMIR, paid_at: str | None = None,
) -> str:
    if paid_at is None:
        if athlete != packages.VLADIMIR:
            raise ValueError("Дата оплаты Ольги обязательна")
        paid_at = datetime.now(MOSCOW).strftime("%Y-%m-%d %H:%M")
    conn = packages.connect()
    try:
        packages.add_package(conn, amount, total, paid_at, athlete=athlete)
        return "✅ Пакет заведён.\n\n" + packages.status_text(conn, _fmt_date, athlete)
    finally:
        conn.close()


async def _show_package(message: Message, athlete: str) -> None:
    if athlete == packages.OLGA:
        awaiting_amount.discard(ALLOWED_USER_ID)
    if athlete == packages.OLGA and not OLGA_CLIENT_ID:
        await message.reply_text("Профиль Ольги не подключён.")
        return
    conn = packages.connect()
    try:
        text = packages.status_text(conn, _fmt_date, athlete)
    finally:
        conn.close()
    await message.reply_text(text, parse_mode="HTML", reply_markup=MENU_KB)


async def cmd_package(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    args = getattr(context, "args", None) or []
    if args not in ([], [packages.OLGA]):
        await update.message.reply_text("Формат: /package или /package olga")
        return
    await _show_package(update.message, args[0] if args else packages.VLADIMIR)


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
            InlineKeyboardButton("❌ Отмена", callback_data="pay:cancel"),
        ],
    ]
    await send("💳 Завести новый пакет Владимира?", reply_markup=InlineKeyboardMarkup(rows))


async def cmd_paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    args = context.args or []
    if not args:
        await _ask_paid(update.message.reply_text)
        return
    if args[0].casefold() == packages.OLGA:
        awaiting_amount.discard(update.effective_user.id)
        if not OLGA_CLIENT_ID:
            await update.message.reply_text("Профиль Ольги не подключён.")
            return
        try:
            _, paid_at, amount, total = args
            paid = datetime.strptime(paid_at, "%Y-%m-%d").date()
            if paid.isoformat() != paid_at or paid > datetime.now(MOSCOW).date():
                raise ValueError
            amount, total = int(amount), int(total)
            if amount <= 0 or total <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text(f"Формат: {packages.OLGA_PAID_USAGE}")
            return
        await update.message.reply_text(
            _create_package(amount, total, athlete=packages.OLGA, paid_at=paid_at),
            parse_mode="HTML", reply_markup=MENU_KB,
        )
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
    if update.message.text == BTN_PAID:
        await _ask_paid(update.message.reply_text)
    else:
        athlete = packages.OLGA if update.message.text == BTN_OLGA_PACKAGE else packages.VLADIMIR
        await _show_package(update.message, athlete)


async def handle_text(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        await update.message.reply_text("⛔ Доступ запрещён.")
        return

    uid = update.effective_user.id
    message = update.message
    text = message.text or ""
    reply = getattr(message, "reply_to_message", None)
    fact = next((fact for (owner, _), fact in pending.items()
                 if owner == uid and reply and reply.message_id == fact.get("date_prompt")), None)
    if fact:
        try:
            corrected = datetime.strptime(text.strip(), "%d.%m.%Y").date()
            if corrected > datetime.now(MOSCOW).date():
                raise ValueError
        except ValueError:
            await _ask_date(message, fact, DATE_RETRY)
            return
        fact.pop("date_prompt")
        fact["date"] = corrected.isoformat()
        fact["source_id"] = _source_id(fact["date"], fact["source_text"])
        _clear_choices(fact)
        await message.reply_text(**_draft_view(fact))
        return
    if (re.fullmatch(r"\s*\d{1,2}\.\d{1,2}\.\d{4}\s*", text)
            or getattr(reply, "text", None) in (DATE_PROMPT, DATE_RETRY)):
        await message.reply_text("Чтобы изменить дату, ответь на приглашение из текущего превью.")
        return

    if uid in awaiting_amount:
        awaiting_amount.discard(uid)
        value = text.strip()
        if re.fullmatch(r"\d[\d ]{2,8}", value) and int(value.replace(" ", "")) > 0:
            await message.reply_text(
                _create_package(int(value.replace(" ", "")), 10), parse_mode="HTML", reply_markup=MENU_KB
            )
            return
    if not text.strip():
        return
    marked_olga, workout_text = split_athlete_marker(text)
    if not workout_text.strip():
        await message.reply_text("После пометки «Ольга» добавь текст тренировки.")
        return
    detected_gym = _detect_gym(workout_text)
    fact = {
        "marked_olga": marked_olga,
        "date": _message_date(message),
        "title": _classify_title(workout_text),
        "gym": detected_gym,
        "detected_gym": detected_gym,
        "source_text": text,
        "workout_text": workout_text,
    }
    fact["source_id"] = _source_id(fact["date"], text)
    pending[uid, message.message_id] = fact
    await message.reply_text(**_draft_view(fact), quote=True)


def _package_owner_matches(session_id: int, date: str, athlete: str) -> bool:
    client_id = OLGA_CLIENT_ID if athlete == packages.OLGA else 0
    if athlete == packages.OLGA and not client_id:
        return False
    uri = ATLAS_DB.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        return db.execute(
            """SELECT 1 FROM planned_sessions s JOIN clients c ON c.id=s.client_id
               JOIN clients owner ON owner.login=? AND owner.archived=0
               WHERE s.id=? AND s.date=? AND s.status='done' AND c.archived=0
               AND c.trainer_id=owner.trainer_id
               AND ((?=0 AND c.id=owner.id) OR (?<>0 AND c.id=? AND c.id<>owner.id))""",
            (CLIENT_LOGIN, session_id, date, client_id, client_id, client_id),
        ).fetchone() is not None


async def _handle_package_callback(q, action: str) -> None:
    fields = action.split(":")
    if len(fields) == 4:
        _, kind, session_id, date = fields
        athlete = packages.VLADIMIR  # Historical buttons were issued for Vladimir only.
    elif len(fields) == 5:
        _, kind, athlete, session_id, date = fields
    else:
        return
    if (kind not in ("coach", "self") or athlete not in packages.ATHLETES
            or not session_id.isascii() or not session_id.isdecimal()
            or not 0 < int(session_id) < 2**63 or session_id != str(int(session_id))):
        return
    try:
        owns_session = await asyncio.to_thread(_package_owner_matches, int(session_id), date, athlete)
    except sqlite3.Error:
        log.exception("Atlas package owner check failed (session %s)", session_id)
        await q.message.reply_text("Не удалось проверить владельца тренировки. Списания нет.")
        return
    if not owns_session:
        await q.message.reply_text("Владелец, дата или статус тренировки изменились. Списания нет.")
        return
    with closing(packages.connect()) as conn:
        if kind == "coach":
            result = packages.record_session(conn, session_id, date, athlete=athlete)
            note = _package_reply(result, conn, athlete)
        else:
            result = {}
            pkg = packages.charged_package(conn, session_id)
            if pkg is not None and pkg["athlete"] != athlete:
                note = _package_reply({"state": "owner_conflict"}, conn, athlete)
            else:
                note = ("ℹ️ Эта тренировка уже учтена в пакете с тренером."
                        if pkg is not None else "🏃 Самостоятельная — в пакет не идёт.")
    markup = q.message.reply_markup
    rows = [row for row in markup.inline_keyboard if any(button.url for button in row)] if markup else []
    if athlete == packages.VLADIMIR and result.get("closed") and result["state"] == "recorded":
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


async def _save_draft(q, key: tuple[int, int], fact: dict, *, target: int = 0, supplement: bool = False) -> None:
    fact.pop("partial_confirm", None)
    fact["saving"] = True
    try:
        result = await asyncio.to_thread(
            _api_import_fact, fact, fact["include_details"],
            target_session_id=target, supplement=supplement,
        )
    except Exception:
        fact.pop("saving", None)
        log.exception("Atlas fact import error")
        view = _draft_view(fact)
        view["text"] = "АТЛАС не подтвердил запись. Можно повторить.\n\n" + view["text"]
        await q.edit_message_text(**view)
        return

    fact.pop("saving", None)
    state = result.get("state")
    if state in ("duplicate_date", "choose_plan", "target_unavailable"):
        _clear_choices(fact)
        choices = result.get("sessions", [])
        if choices:
            fact["choices"] = choices
            fact["choice_state"] = state
        view = _draft_view(fact)
        if not choices:
            view["text"] = "Сессия изменилась. Проверь дату и повтори запись.\n\n" + view["text"]
        await q.edit_message_text(**view)
        return

    session_id = result.get("id")
    if not session_id or state not in ("created", "completed_plan", "duplicate_source", "supplemented"):
        view = _draft_view(fact)
        view["text"] = "АТЛАС не подтвердил запись. Можно повторить.\n\n" + view["text"]
        await q.edit_message_text(**view)
        return

    pending.pop(key, None)
    messages = {
        "created": "✅ Тренировка записана в АТЛАС.",
        "completed_plan": "✅ План отмечен выполненным. Исходный текст сохранён.",
        "duplicate_source": "ℹ️ Это сообщение уже сохранено.",
        "supplemented": "✅ Исходный текст добавлен к тренировке. Подходы сохранены.",
    }
    message = f"{messages[state]}\n<b>{_athlete_name(fact)}</b> · {_fmt_date(fact['date'])}"
    slots = result.get("slots", 0)
    if slots:
        message += f"\nДобавлено упражнений: {slots}, подходов: {result.get('sets', 0)}."
        remaining = len(fact["parsed"]["text_only"])
        if remaining:
            message += f"\nСтрок с неразобранными деталями в исходнике: {remaining}."
    elif state in ("created", "completed_plan"):
        message += "\nИсходный текст сохранён. Новых подходов не добавлено."
    rows = []
    if not fact.get("client_id"):
        rows.append([InlineKeyboardButton("↗ Открыть в Atlas", url=f"{APP_URL}/me/sessions/{session_id}")])
    athlete = packages.OLGA if fact.get("client_id") else packages.VLADIMIR
    if (
        state in ("created", "completed_plan") or (
            state == "duplicate_source" and result.get("source_kind") != "supplement" and not supplement
        )
    ):
        message += "\n\n👤 Это была тренировка с тренером?"
        rows.append(_pk_kb(session_id, fact["date"], athlete))
    try:
        await q.edit_message_text(
            message, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        )
    except Exception:
        log.exception("post-save Telegram edit failed (Atlas session %s already saved)", session_id)


async def handle_callback(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    q = update.callback_query
    uid = update.effective_user.id
    action = q.data or ""

    if action.startswith("w:"):
        revision, _, action = action[2:].partition(":")
        key = next((key for key, fact in pending.items()
                    if key[0] == uid and revision == fact.get("revision")), None)
        if key is None:
            await q.answer("Это старое превью. Используй последнее превью этого черновика.")
            return
        fact = pending[key]
        if action == "athlete:olga" and not OLGA_CLIENT_ID:
            await q.answer("Профиль Ольги не подключён.")
            return
        choosing = "client_id" not in fact
        if choosing != (action in ("athlete:vladimir", "athlete:olga")) and action != "cancel":
            await q.answer("Сначала подтверди спортсмена." if choosing else "Эта кнопка устарела.")
            return
        if action in ("confirm:parsed", "confirm:fact") and (
            "gyms" in fact or fact.get("choices")
            or (action == "confirm:parsed" and not fact["parsed"]["exercises"])
        ):
            await q.answer("Сначала закончи выбор в превью.")
            return
        fact["revision"] = None
        await q.answer()
        if action == "cancel":
            del pending[key]
            await q.edit_message_text("❌ Отменено.")
        elif choosing:
            fact["client_id"] = OLGA_CLIENT_ID if action == "athlete:olga" else 0
            if "parsed" not in fact:
                try:
                    known = await asyncio.to_thread(_known_exercises)
                except sqlite3.Error:
                    log.exception("exercise catalog error")
                    known = set()
                fact["parsed"] = parse_workout(fact["workout_text"], known)
            await _ask_gym(fact)
            await q.edit_message_text(**_draft_view(fact))
        elif action == "athlete":
            del fact["client_id"]
            _clear_choices(fact)
            await q.edit_message_text(**_draft_view(fact))
        elif action == "date":
            await q.edit_message_reply_markup(reply_markup=None)
            await _ask_date(q.message, fact, DATE_PROMPT)
        elif action == "choose-gym":
            _clear_choices(fact)
            await _choose_gym(fact)
            await q.edit_message_text(**_draft_view(fact))
        elif action.startswith("gym:") and fact.get("gyms") is not None:
            choice = action.removeprefix("gym:")
            gyms = fact["gyms"]
            if choice == "none":
                fact["gym"] = None
            elif choice.isdecimal() and int(choice) < len(gyms):
                fact["gym"] = gyms[int(choice)]
            else:
                return
            del fact["gyms"]
            fact.pop("gym_hint", None)
            await q.edit_message_text(**_draft_view(fact))
        elif action == "confirm:parsed":
            # Частичный разбор сохраняется только после отдельного подтверждения.
            if fact["parsed"].get("text_only") and not fact.get("partial_confirm"):
                fact["partial_confirm"] = True
                await q.edit_message_text(**_draft_view(fact))
                return
            fact["include_details"] = True
            await _save_draft(q, key, fact)
        elif action == "confirm-partial":
            fact["include_details"] = True
            await _save_draft(q, key, fact)
        elif action == "back":
            fact.pop("partial_confirm", None)
            await q.edit_message_text(**_draft_view(fact))
        elif action == "confirm:fact":
            fact["include_details"] = False
            await _save_draft(q, key, fact)
        elif action.startswith("target:"):
            chosen = next((item for item in fact.get("choices", [])
                           if str(item["id"]) == action.removeprefix("target:")), None)
            if chosen and chosen["status"] == "done":
                fact["supplement_target"] = chosen
                await q.edit_message_text(**_draft_view(fact))
            elif chosen:
                await _save_draft(q, key, fact, target=chosen["id"])
        elif action == "change-target" and fact.get("supplement_target"):
            del fact["supplement_target"]
            await q.edit_message_text(**_draft_view(fact))
        elif action == "confirm-supplement" and fact.get("supplement_target"):
            await _save_draft(q, key, fact, target=fact["supplement_target"]["id"], supplement=True)
        return

    if action.startswith(("confirm", "gym:")) or action == "cancel":
        await q.answer("Эта кнопка устарела.")
        return
    await q.answer()
    if action in ("pay:ask", "pay:same", "pay:other", "pay:cancel"):
        if action == "pay:cancel":
            awaiting_amount.discard(uid)
            await q.edit_message_text("❌ Отменено.")
        elif action == "pay:ask":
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
    elif action.startswith("pk:"):
        await _handle_package_callback(q, action)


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
        MessageHandler(filters.Regex(f"^({BTN_PACKAGE}|{BTN_PAID}|{BTN_OLGA_PACKAGE})$"), handle_menu)
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(handle_callback))
    log.info("workout-bot started: fact-first Atlas mode")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
