"""Справочник названий упражнений АТЛАСА для разбора Telegram-тренировок.

Парсер сопоставляет название упражнения со справочником, чтобы не создавать
новые записи из опечаток и мусорных строк. АТЛАС при импорте неизвестного
названия создаёт упражнение с пустым ``kind``; такие записи тоже нужны, иначе
одно и то же упражнение разбирается только один раз. Строки с числами
(например, «жим … 15-12-10-10») и заголовки суперсетов в справочник не
попадают: строгий парсер всё равно не может выдать их как название.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


KNOWN_EXERCISES_SQL = """
    SELECT normalized_name FROM exercises
    WHERE normalized_name <> ''
      AND normalized_name NOT GLOB '*[0-9]*'
      AND normalized_name NOT GLOB 'супер*'
    UNION
    SELECT a.normalized_alias FROM exercise_aliases a
    JOIN exercises e ON e.id = a.exercise_id
    WHERE e.normalized_name <> ''
      AND e.normalized_name NOT GLOB '*[0-9]*'
      AND e.normalized_name NOT GLOB 'супер*'
"""


def load_known_exercises(db_path: str | Path) -> set[str]:
    """Читает АТЛАС в read-only режиме; возвращает нормализованные названия."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        return {row[0] for row in db.execute(KNOWN_EXERCISES_SQL)}
