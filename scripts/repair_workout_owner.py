#!/usr/bin/env python3
"""Verify or repair one confirmed, standalone Telegram workout and its incorrect charge."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace


def require(condition, message):
    if not condition:
        raise ValueError(message)


def split_destination(db, proof, split):
    require(split.comment_id != proof.comment_id and split.date != proof.date,
            "Дополнение должно относиться к другому комментарию и другой дате")
    row = db.execute(
        """SELECT planned_session_id,body,import_system,import_source_id,import_kind
           FROM session_comments WHERE id=?""", (split.comment_id,),
    ).fetchone()
    require(row and row[2] == "telegram-bot" and
            hashlib.sha256(row[1].encode()).hexdigest() == split.source_sha256,
            "Исходный текст отделяемого комментария отличается от проверенного")
    origin, body, _, source, kind = row
    digest = hashlib.sha256(f"{split.date}\n{body.strip()}".encode()).hexdigest()[:32]
    corrected_source = f"{split.date}:{digest}"
    target = None
    if origin == proof.session_id:
        require((source, kind) == (split.source_id, "supplement"),
                "Метаданные отделяемого дополнения изменились")
    else:
        target = origin
        owner = db.execute(
            """SELECT client_id,date,status,source_system,source_workout_id,mesocycle_id,meso_day_id
               FROM planned_sessions WHERE id=?""", (target,),
        ).fetchone()
        require(owner == (proof.to_client, split.date, "done", "telegram-bot", corrected_source, None, None)
                and (source, kind) == (corrected_source, "fact"),
                "Дополнение уже находится в другой сессии")
    require(db.execute(
        """SELECT 1 FROM planned_sessions s LEFT JOIN session_comments c ON c.planned_session_id=s.id
           WHERE s.client_id=? AND s.id<>? AND
           (s.date=? OR (s.source_system='telegram-bot' AND s.source_workout_id IN (?,?))
                     OR (c.import_system='telegram-bot' AND c.import_source_id IN (?,?)))""",
        (proof.to_client, target or 0, split.date, corrected_source, split.source_id,
         corrected_source, split.source_id),
    ).fetchone() is None, "На исправленную дату уже есть сессия получателя или тот же источник")
    return target, corrected_source


def repair(atlas, packages, proof, *, apply=False, split=None):
    if not atlas.is_file() or not packages.is_file() or atlas.samefile(packages):
        raise ValueError("Нужны два существующих разных файла SQLite")
    mode = "rw" if apply else "ro"
    atlas_uri = atlas.resolve().as_uri() + "?mode=" + mode
    packages_uri = packages.resolve().as_uri() + "?mode=" + mode
    sid = proof.session_id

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
        target, corrected_source = split_destination(db, proof, split) if split else (None, None)
        comments = db.execute(
            """SELECT id,body,import_system,import_source_id,import_kind
               FROM session_comments WHERE planned_session_id=?""", (sid,),
        ).fetchall()
        expected = {proof.comment_id}
        if split and target is None:
            expected.add(split.comment_id)
        require({c[0] for c in comments} == expected, "Состав комментариев изменился")
        comment_id, body, system, source_id, kind = next(c for c in comments if c[0] == proof.comment_id)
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
            if split and target is None:
                target = db.execute(
                    """INSERT INTO planned_sessions(client_id,date,label,status,source_system,source_workout_id)
                       VALUES(?,?,'Тренировка','done','telegram-bot',?)""",
                    (proof.to_client, split.date, corrected_source),
                ).lastrowid
                require(db.execute(
                    """UPDATE session_comments SET planned_session_id=?,import_source_id=?,import_kind='fact'
                       WHERE id=? AND planned_session_id=?""",
                    (target, corrected_source, split.comment_id, sid),
                ).rowcount == 1, "Не удалось отделить ровно один комментарий")
            if move:
                require(db.execute("UPDATE planned_sessions SET client_id=? WHERE id=? AND client_id=?",
                                   (proof.to_client, sid, proof.from_client)).rowcount == 1,
                        "Не удалось перенести ровно одну строку")
            if charge is not None:
                require(db.execute("DELETE FROM ledger.package_sessions WHERE session_id=? AND package_id=?",
                                   (str(sid), proof.package_id)).rowcount == 1,
                        "Не удалось снять ровно одно списание")
        return move, charge is not None, used, target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--atlas", type=Path, required=True)
    parser.add_argument("--packages", type=Path, required=True)
    for name in ("session-id", "from-client", "to-client", "comment-id", "slots", "sets",
                 "package-id", "package-total", "remaining-used"):
        parser.add_argument(f"--{name}", type=int, required=True)
    for name in ("date", "source-id", "source-sha256"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--split-proof", type=Path, help="JSON proof for the supplement and its corrected date")
    parser.add_argument("--apply", action="store_true", help="Apply after verified backups and a write pause")
    args = parser.parse_args()
    if (args.from_client == args.to_client or not re.fullmatch(r"[0-9a-f]{64}", args.source_sha256)
            or not 0 <= args.remaining_used < args.package_total):
        parser.error("Некорректные параметры проверки")
    try:
        if date.fromisoformat(args.date).isoformat() != args.date:
            raise ValueError("Дата должна быть в формате ГГГГ-ММ-ДД")
        split = None
        if args.split_proof:
            data = json.loads(args.split_proof.read_text(encoding="utf-8"))
            require(isinstance(data, dict) and set(data) == {"comment_id", "date", "source_id", "source_sha256"}
                    and type(data["comment_id"]) is int and data["comment_id"] > 0
                    and all(isinstance(data[k], str) for k in ("date", "source_id", "source_sha256"))
                    and re.fullmatch(r"[0-9a-f]{64}", data["source_sha256"])
                    and date.fromisoformat(data["date"]).isoformat() == data["date"],
                    "Некорректное описание отделяемого комментария")
            split = SimpleNamespace(**data)
        move, undo, used, target = repair(args.atlas, args.packages, args, apply=args.apply, split=split)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Остановлено: {exc}\n")
    prefix = "Применено" if args.apply else "Предпросмотр"
    print(f"{prefix}. Сессия №{args.session_id}: перенос {int(move)}, "
          f"снятие списания {int(undo)}, счётчик {used} → {used - int(undo)}.")
    if split:
        print(f"Комментарий №{split.comment_id}: сессия №{target} за {split.date}." if target is not None
              else f"Комментарий №{split.comment_id}: будет создана отдельная сессия за {split.date}.")


if __name__ == "__main__":
    main()
