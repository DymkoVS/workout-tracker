#!/usr/bin/env python3
"""Verify or repair one confirmed, standalone Telegram workout and its incorrect charge."""

import argparse
import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path


def repair(atlas, packages, proof, *, apply=False):
    if not atlas.is_file() or not packages.is_file() or atlas.samefile(packages):
        raise ValueError("Нужны два существующих разных файла SQLite")
    mode = "rw" if apply else "ro"
    atlas_uri = atlas.resolve().as_uri() + "?mode=" + mode
    packages_uri = packages.resolve().as_uri() + "?mode=" + mode
    sid = proof.session_id

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    with closing(sqlite3.connect(atlas_uri, uri=True, timeout=5)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("ATTACH DATABASE ? AS ledger", (packages_uri,))
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        clients = db.execute(
            "SELECT trainer_id FROM clients WHERE id IN (?,?) AND archived=0",
            (proof.from_client, proof.to_client),
        ).fetchall()
        require(len(clients) == 2 and clients[0] == clients[1], "Карточки или тренер изменились")
        current = db.execute(
            """SELECT client_id,date,status,source_system,source_workout_id,
                      mesocycle_id,meso_day_id,source_session_id
               FROM planned_sessions WHERE id=?""", (sid,),
        ).fetchone()
        require(current and current[0] in (proof.from_client, proof.to_client)
                and current[1:] == (proof.date, "done", "telegram-bot", proof.source_id, None, None, None),
                "Сессия, дата, источник или план отличаются от проверенных")
        comments = db.execute(
            """SELECT id,body,import_system,import_source_id,import_kind
               FROM session_comments WHERE planned_session_id=?""", (sid,),
        ).fetchall()
        require(len(comments) == 1, "Состав комментариев изменился")
        comment_id, body, system, source_id, kind = comments[0]
        require(comment_id == proof.comment_id and (system, source_id, kind) ==
                ("telegram-bot", proof.source_id, "fact")
                and hashlib.sha256(body.encode()).hexdigest() == proof.source_sha256,
                "Исходный комментарий отличается от проверенного")
        slots, sets, done = db.execute(
            """SELECT count(DISTINCT s.id),count(t.id),count(CASE WHEN t.done=1 THEN 1 END)
               FROM session_slots s LEFT JOIN sets t ON t.session_slot_id=s.id
               WHERE s.planned_session_id=?""", (sid,),
        ).fetchone()
        require((slots, sets, done) == (proof.slots, proof.sets, proof.sets),
                "Количество упражнений или подходов изменилось")
        for table, column in (
            ("session_health_metrics", "planned_session_id"),
            ("session_feedback", "planned_session_id"),
            ("coach_decisions", "planned_session_id"),
            ("coach_decisions", "applied_to_session_id"),
            ("planned_sessions", "source_session_id"),
        ):
            require(db.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (sid,)).fetchone() is None,
                    f"Появилась зависимость {table}.{column}")
        require(db.execute(
            """SELECT 1 FROM planned_sessions s LEFT JOIN session_comments c ON c.planned_session_id=s.id
               WHERE s.client_id=? AND s.id<>? AND
               (s.date=? OR (s.source_system='telegram-bot' AND s.source_workout_id=?)
                         OR (c.import_system='telegram-bot' AND c.import_source_id=?))""",
            (proof.to_client, sid, proof.date, proof.source_id, proof.source_id),
        ).fetchone() is None, "У получателя уже есть сессия на дату или тот же источник")

        scoped = any(c[1] == "athlete" for c in db.execute("PRAGMA ledger.table_info(packages)"))
        owner_column = "athlete" if scoped else "'vladimir'"
        package = db.execute(
            f"SELECT sessions_total,closed_at,{owner_column} FROM ledger.packages WHERE id=?",
            (proof.package_id,),
        ).fetchone()
        require(package == (proof.package_total, None, "vladimir"), "Пакет или его статус изменился")
        charge = db.execute(
            "SELECT package_id,date FROM ledger.package_sessions WHERE session_id=?", (str(sid),),
        ).fetchone()
        require(charge is None or charge == (proof.package_id, proof.date),
                "Списание относится к другому пакету или дате")
        used = db.execute(
            "SELECT count(*) FROM ledger.package_sessions WHERE package_id=?", (proof.package_id,),
        ).fetchone()[0]
        require(used == proof.remaining_used + int(charge is not None),
                "Число списаний пакета отличается от проверенного")

        move = current[0] == proof.from_client
        if apply:
            if move:
                require(db.execute("UPDATE planned_sessions SET client_id=? WHERE id=? AND client_id=?",
                                   (proof.to_client, sid, proof.from_client)).rowcount == 1,
                        "Не удалось перенести ровно одну строку")
            if charge is not None:
                require(db.execute("DELETE FROM ledger.package_sessions WHERE session_id=? AND package_id=?",
                                   (str(sid), proof.package_id)).rowcount == 1,
                        "Не удалось снять ровно одно списание")
        return move, charge is not None, used


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--atlas", type=Path, required=True)
    parser.add_argument("--packages", type=Path, required=True)
    for name in ("session-id", "from-client", "to-client", "comment-id", "slots", "sets",
                 "package-id", "package-total", "remaining-used"):
        parser.add_argument(f"--{name}", type=int, required=True)
    for name in ("date", "source-id", "source-sha256"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--apply", action="store_true", help="Apply after verified backups and a write pause")
    args = parser.parse_args()
    if (args.from_client == args.to_client or not re.fullmatch(r"[0-9a-f]{64}", args.source_sha256)
            or not 0 <= args.remaining_used < args.package_total):
        parser.error("Некорректные параметры проверки")
    try:
        if date.fromisoformat(args.date).isoformat() != args.date:
            raise ValueError("Дата должна быть в формате ГГГГ-ММ-ДД")
        move, undo, used = repair(args.atlas, args.packages, args, apply=args.apply)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Остановлено: {exc}\n")
    prefix = "Применено" if args.apply else "Предпросмотр"
    print(f"{prefix}. Сессия №{args.session_id}: перенос {int(move)}, "
          f"снятие списания {int(undo)}, счётчик {used} → {used - int(undo)}.")


if __name__ == "__main__":
    main()
