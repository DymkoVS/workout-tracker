#!/usr/bin/env python3
"""Безопасный предпросмотр и точечное обогащение fact-only тренировок Atlas."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

try:
    from exercise_catalog import load_known_exercises
    from workout_parser import compact_set_summary, parse_workout, split_athlete_marker
except ModuleNotFoundError:  # pragma: no cover
    from bot.exercise_catalog import load_known_exercises
    from bot.workout_parser import compact_set_summary, parse_workout, split_athlete_marker


DEFAULT_DB = "/opt/atlas/data/coach.db"


def safe_to_apply(parsed: dict) -> bool:
    return bool(parsed.get("exercises")) and not (parsed.get("warnings") or parsed.get("text_only"))


def read_fact_only(db_path: str) -> list[dict]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            """
            SELECT ps.id, ps.date, ps.label, ps.source_system, ps.client_id, c.login AS client_login,
                   ps.source_workout_id, COALESCE(g.name, '') AS gym,
                   (SELECT sc.body FROM session_comments sc
                    WHERE sc.planned_session_id = ps.id AND sc.author_type='trainer'
                      AND (sc.import_kind='' OR (sc.import_kind='fact'
                           AND sc.import_system=ps.source_system AND sc.import_source_id=ps.source_workout_id))
                    ORDER BY sc.id LIMIT 1) AS source_text
            FROM planned_sessions ps
            JOIN clients c ON c.id=ps.client_id AND c.archived=0
            LEFT JOIN gyms g ON g.id = ps.gym_id
            WHERE ps.source_system IN ('telegram', 'telegram-bot')
              AND ps.status = 'done'
              AND NOT EXISTS (
                  SELECT 1 FROM session_slots ss WHERE ss.planned_session_id = ps.id
              )
            ORDER BY ps.date, ps.id
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def parse_row(row: dict, known_names: set[str] | None = None) -> dict:
    _, workout_text = split_athlete_marker(row.get("source_text") or "")
    parsed = parse_workout(workout_text, known_names)
    return {
        **row,
        "parsed": parsed,
        "summary": [
            {
                "name": exercise["name"],
                "sets": compact_set_summary(exercise["sets"]),
            }
            for exercise in parsed["exercises"]
        ],
        "set_count": sum(len(exercise["sets"]) for exercise in parsed["exercises"]),
        "safe": safe_to_apply(parsed),
    }


def public_report(item: dict) -> dict:
    return {
        "id": item["id"],
        "date": item["date"],
        "label": item["label"],
        "exercises": item["summary"],
        "set_count": item["set_count"],
        "estimated": item["parsed"]["estimated_sets"],
        "warnings": item["parsed"]["warnings"],
        "safe": item["safe"],
    }


def import_item(item: dict) -> dict:
    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")
    token = os.getenv("ATLAS_IMPORT_TOKEN") or os.environ["IMPORT_API_TOKEN"]
    base_url = os.getenv("ATLAS_API_BASE_URL", "http://localhost:8090").rstrip("/")
    client_login = os.getenv("ATLAS_CLIENT_LOGIN", "Vladimir")
    second = int(os.getenv("ATLAS_OLGA_CLIENT_ID") or "0")
    is_second = second > 0 and item["client_id"] == second
    if not is_second and item["client_login"] != client_login:
        raise ValueError("Владелец сессии не входит в разрешённые профили")
    target_id = item["id"]
    author = os.getenv("ATLAS_TELEGRAM_AUTHOR", "Александра (Telegram)")
    payload = {
        "client_login": client_login,
        **({"client_id": second} if is_second else {}),
        "target_session_id": target_id,
        "date": item["date"],
        "label": item["label"],
        "gym": item["gym"],
        "source_id": item["source_workout_id"],
        "source_system": item["source_system"],
        "source_text": item["source_text"],
        "author_name": author,
        "exercises": [
            {
                "name": exercise["name"],
                "sets": [
                    {
                        "weight": set_item.get("weight"),
                        "reps": set_item.get("reps"),
                        "note": set_item.get("note", ""),
                    }
                    for set_item in exercise["sets"]
                ],
            }
            for exercise in item["parsed"]["exercises"]
        ],
    }
    request = urllib.request.Request(
        f"{base_url}/api/import/fact",
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
            if result.get("id") != target_id or result.get("state") != "duplicate_source":
                raise RuntimeError("АТЛАС не подтвердил дополнение указанной сессии")
            return result
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Atlas HTTP {exc.code}: {exc.read().decode()[:300]}") from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.getenv("ATLAS_DB", DEFAULT_DB))
    parser.add_argument("--apply-session", type=int, action="append", default=[])
    parser.add_argument("--expect-counts", type=int, nargs=2, metavar=("EXERCISES", "SETS"))
    args = parser.parse_args()
    if args.expect_counts and len(args.apply_session) != 1:
        parser.error("--expect-counts requires exactly one --apply-session")

    known_names = load_known_exercises(args.db)
    items = [parse_row(row, known_names) for row in read_fact_only(args.db)]
    if not args.apply_session:
        print(json.dumps([public_report(item) for item in items], ensure_ascii=False, indent=2))
        return 0

    by_id = {item["id"]: item for item in items}
    results = []
    for session_id in args.apply_session:
        item = by_id.get(session_id)
        if item is None:
            raise SystemExit(f"session {session_id}: fact-only запись не найдена")
        if not item["safe"]:
            raise SystemExit(f"session {session_id}: есть предупреждения, импорт запрещён")
        if args.expect_counts and args.expect_counts != [len(item["summary"]), item["set_count"]]:
            raise SystemExit(f"session {session_id}: изменилось число упражнений или подходов")
        result = import_item(item)
        if args.expect_counts and args.expect_counts != [result["slots"], result["sets"]]:
            raise SystemExit(f"session {session_id}: АТЛАС вернул неожиданные счётчики деталей")
        results.append({"id": session_id, "result": result})
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
