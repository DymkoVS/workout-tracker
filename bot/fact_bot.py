#!/usr/bin/env python3
"""Telegram-бот fact-first записи тренировок в АТЛАС.

Поток: переслать текст Александры → проверить дату/зал/название → один тап
«Записать». Бот сохраняет выполненную сессию и исходный текст; упражнения и
подходы не выдумывает. Дата нативного forward берётся из исходного сообщения,
для обычного текста — московская дата сообщения боту.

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
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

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


def _api_import_fact(fact: dict) -> dict:
    return _api(
        "POST",
        "/api/import/fact",
        {
            "client_login": CLIENT_LOGIN,
            "date": fact["date"],
            "label": fact["title"],
            "gym": fact.get("gym") or "",
            "source_id": fact["source_id"],
            "source_text": fact["source_text"],
            "author_name": AUTHOR_NAME,
        },
    )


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
    source = fact["source_text"]
    if len(source) > 1200:
        source = source[:1200].rstrip() + "…"
    return "\n".join(
        [
            f"📌 <b>{html.escape(fact['title'])}</b>",
            f"📅 {_fmt_date(fact['date'])}",
            f"🏋 {html.escape(fact.get('gym') or 'зал не указан')}",
            "",
            "Сохраню факт тренировки и исходный текст — без выдуманных упражнений и подходов.",
            "",
            f"<pre>{html.escape(source)}</pre>",
        ]
    )


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Записать в Atlas", callback_data="confirm"),
            InlineKeyboardButton("❌ Отмена", callback_data="cancel"),
        ]]
    )


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    await update.message.reply_text(
        "Перешли сюда сообщение Александры с тренировкой. Я возьму дату исходного "
        "сообщения, сохраню факт и полный текст в Atlas.\n\n"
        "Для обычного скопированного текста используется сегодняшняя московская дата.\n"
        "/cancel — отменить текущую запись"
    )


async def cmd_cancel(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        return
    pending.pop(update.effective_user.id, None)
    await update.message.reply_text("Отменено.")


async def handle_text(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _auth(update):
        await update.message.reply_text("⛔ Доступ запрещён.")
        return

    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    fact = {
        "date": _message_date(update.message),
        "title": _classify_title(text),
        "gym": _detect_gym(text),
        "source_text": text,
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

    await update.message.reply_text(_preview(fact), parse_mode="HTML", reply_markup=_confirm_kb())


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
        await q.edit_message_text(_preview(fact), parse_mode="HTML", reply_markup=_confirm_kb())
        return

    if action == "cancel":
        pending.pop(uid, None)
        await q.edit_message_text("❌ Отменено.")
        return

    if action != "confirm":
        return
    fact = pending.get(uid)
    if not fact:
        await q.edit_message_text("Нет данных. Перешли сообщение заново.")
        return

    await q.edit_message_text("⏳ Сохраняю факт тренировки в Atlas...")
    try:
        result = await asyncio.to_thread(_api_import_fact, fact)
    except Exception as exc:
        log.exception("Atlas import error")
        await q.edit_message_text(
            f"❌ Atlas не сохранил тренировку: {html.escape(str(exc))}", parse_mode="HTML"
        )
        return

    pending.pop(uid, None)
    session_id = result.get("id")
    state = result.get("state")
    open_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↗ Открыть в Atlas", url=f"{APP_URL}/me/sessions/{session_id}")]]
    )
    if state == "duplicate_date":
        message = f"ℹ️ На {_fmt_date(fact['date'])} тренировка уже есть. Дубликат не создавал."
    elif state == "duplicate_source":
        message = f"ℹ️ Это сообщение уже было записано за {_fmt_date(fact['date'])}."
    elif state == "completed_plan":
        message = (
            f"✅ Плановая тренировка отмечена выполненной за {_fmt_date(fact['date'])}; "
            "текст сохранён."
        )
    else:
        message = f"✅ <b>{html.escape(fact['title'])}</b> — записана за {_fmt_date(fact['date'])}."
    try:
        await q.edit_message_text(message, parse_mode="HTML", reply_markup=open_kb)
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
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(handle_callback))
    log.info("workout-bot started: fact-first Atlas mode")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
