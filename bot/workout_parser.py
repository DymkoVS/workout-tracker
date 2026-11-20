"""Консервативный разбор сообщений Александры с тренировками.

Парсер намеренно не пытается понимать любой свободный текст. Он извлекает
только нумерованные упражнения и явную запись вида ``вес×повторы[×подходы]``.
Диапазоны сохраняются в заметке, а для числовой аналитики используется нижняя
граница — это не завышает выполненный результат. Исходное сообщение всегда
остаётся в комментарии Atlas.
"""

from __future__ import annotations

import re
from typing import Any


_NUMBER = r"\d+(?:[.,]\d+)?"
_TOKEN_RE = re.compile(
    rf"""
    (?P<whole>
      (?:(?P<body>б\s*/\s*в|без\s+веса|собственн\w*\s+вес|пустая|по\s+рублю)
       |
       (?:(?P<per>по)\s+)?(?P<plus>\+)?
       (?P<wlo>{_NUMBER})
       (?:\s*(?:кг\s*)?[-–—]\s*(?P<whi>{_NUMBER})\s*(?:кг)?)?
       \s*(?P<unit>кг|к(?:уб(?:а|ов)?)?|плюх(?:а|и)?|зам(?:ок|ка|ков))?
      )
      \s*[×xх]\s*
      (?:(?:до\s*)?(?P<rlo>\d+)(?:\s*[-–—]\s*(?P<rhi>\d+))?|(?P<failure>отказ\w*))
      (?P<slash>(?:\s*/\s*(?:до\s*)?\d+(?:\s*[-–—]\s*\d+)?)*)
      (?:\s*(?:[×xх]\s*(?P<count>\d+)|\(\s*(?P<count_paren>\d+)\s*\)))?
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_NUMBERED_RE = re.compile(r"^\s*(\d{1,2})[.)]\s*(.+)$")
_DATE_MARKER_RE = re.compile(r"\b\d{1,2}\.\d{2}(?:\.\d{2,4})?\b")
_TELEGRAM_META_RE = re.compile(
    r"^Telegram\s+message\d+\s*·\s*\d{1,2}\s+[A-Za-z]+\s+\d{4},",
    re.IGNORECASE,
)
_WEIGHT_CHAIN_RE = re.compile(
    rf"(?<!\d)(?P<weights>{_NUMBER}(?:\s*[-–—]\s*{_NUMBER}){{2,}})"
    rf"\s*[×xх]\s*(?P<reps>\d+(?:\s*[-–—]\s*\d+)?)"
    rf"\s*[×xх]\s*(?P<count>\d+)",
    re.IGNORECASE,
)
_INLINE_EXERCISE_SLASH_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])\s*/\s*(?=[A-Za-zА-Яа-яЁё])"
)
_SPACE_RE = re.compile(r"\s+")


def _number(value: str) -> float:
    return float(value.replace(",", "."))


def _display_number(value: float | None) -> str:
    if value is None:
        return "б/в"
    if value.is_integer():
        return str(int(value))
    return (f"{value:.2f}").rstrip("0").rstrip(".").replace(".", ",")


def _clean_name(raw: str) -> str:
    name = raw.strip(" \t/–—-:.;")
    name = re.sub(r"(?i)^супер\s*(?:серия|сет)\s*:\s*", "", name)
    # Инструкция после точки — не часть канонического названия упражнения.
    name = name.split(".", 1)[0]
    name = re.sub(r"[💪🏻🚗🔐]+", "", name)
    return _SPACE_RE.sub(" ", name).strip(" \t/–—-:.;")


def _range_text(lo: str, hi: str | None) -> str:
    return lo if not hi else f"{lo}–{hi}"


def _parse_token(match: re.Match[str]) -> list[dict[str, Any]]:
    source = _SPACE_RE.sub(" ", match.group("whole")).strip()
    body = match.group("body")
    unit = (match.group("unit") or "").casefold()
    estimated = False
    notes: list[str] = []

    weight: float | None
    if body:
        weight = None
        notes.append("без числового веса")
    elif unit and unit != "кг":
        weight = None
        notes.append(f"вес указан не в кг: {source.split('×', 1)[0].strip()}")
        estimated = True
    else:
        weight = _number(match.group("wlo"))
        if match.group("whi"):
            estimated = True
            notes.append(
                "диапазон веса "
                + _range_text(match.group("wlo"), match.group("whi"))
                + "; записана нижняя граница"
            )
        if match.group("per"):
            notes.append("вес указан на сторону/в руку")
        if match.group("plus"):
            notes.append("указан дополнительный вес")

    reps_values: list[tuple[int | None, str | None]] = []
    if match.group("failure"):
        reps_values.append((None, "до отказа"))
        estimated = True
    else:
        rlo = int(match.group("rlo"))
        rhi = match.group("rhi")
        rep_note = None
        if rhi:
            estimated = True
            rep_note = f"диапазон повторов {rlo}–{int(rhi)}; записана нижняя граница"
        reps_values.append((rlo, rep_note))
        slash = match.group("slash") or ""
        for raw in re.findall(r"/\s*(?:до\s*)?(\d+)(?:\s*[-–—]\s*(\d+))?", slash):
            lo, hi = int(raw[0]), raw[1]
            note = None
            if hi:
                estimated = True
                note = f"диапазон повторов {lo}–{int(hi)}; записана нижняя граница"
            reps_values.append((lo, note))

    count = int(match.group("count") or match.group("count_paren") or "1")
    if len(reps_values) > 1:
        count = 1  # 15/12/10 — это уже три отдельных подхода.
    count = min(max(count, 1), 20)

    result: list[dict[str, Any]] = []
    for reps, rep_note in reps_values:
        for _ in range(count):
            set_notes = list(notes)
            if rep_note:
                set_notes.append(rep_note)
            result.append(
                {
                    "weight": weight,
                    "reps": reps,
                    "note": "; ".join(set_notes),
                    "notation": source,
                    "estimated": estimated or bool(rep_note),
                }
            )
    return result


def _parse_segment(segment: str) -> tuple[dict[str, Any] | None, str | None]:
    def expand_chain(match: re.Match[str]) -> str:
        weights = re.split(r"\s*[-–—]\s*", match.group("weights"))
        count = int(match.group("count"))
        if len(weights) != count:
            return match.group(0)
        return ", ".join(f"{weight}×{match.group('reps')}" for weight in weights)

    segment = _WEIGHT_CHAIN_RE.sub(expand_chain, segment)
    matches = list(_TOKEN_RE.finditer(segment))
    name = _clean_name(segment[: matches[0].start()] if matches else segment)
    if not name:
        return None, "строка с подходами без названия упражнения"
    if not matches:
        return None, f"не разобраны подходы: {name}"
    # Даты внутри строки обычно разделяют результаты разных посещений. Такой
    # накопительный текст нельзя безопасно превращать в один факт.
    if _DATE_MARKER_RE.search(segment):
        return None, f"несколько дат/версий в строке: {name}"

    sets: list[dict[str, Any]] = []
    for match in matches:
        sets.extend(_parse_token(match))
    if len(sets) > 8:
        return None, f"слишком много вариантов в одной строке: {name}"
    if not sets:
        return None, f"не разобраны подходы: {name}"
    return {"name": name, "sets": sets}, None


def _segments(text: str) -> tuple[list[str], list[str]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.replace("✕", "×")
    normalized = re.sub(r"(?i)по\s+по\s*", "по ", normalized)
    lines = [_SPACE_RE.sub(" ", line).strip() for line in normalized.splitlines()]

    segments: list[str] = []
    warnings: list[str] = []
    current_superset = False
    for line in lines:
        if not line:
            continue
        if _TELEGRAM_META_RE.match(line):
            continue
        if line.casefold().startswith("тренировк"):
            continue
        numbered = _NUMBERED_RE.match(line)
        if numbered:
            content = numbered.group(2).strip()
            parts = [part for part in _INLINE_EXERCISE_SLASH_RE.split(content) if part.strip()]
            segments.extend(parts)
            current_superset = "супер" in content.casefold()
            continue

        has_token = bool(_TOKEN_RE.search(line))
        starts_as_component = line.startswith("/") or (
            current_superset and has_token and bool(re.match(r"^[A-Za-zА-Яа-яЁё/]", line))
        )
        if starts_as_component:
            segments.append(line.lstrip("/ "))
            continue

        # Ненумерованные строки с одними числами в старых сообщениях часто
        # являются отдельными результатами прошлых дат. Не приклеиваем их к
        # предыдущему упражнению и не выдаём за текущие подходы.
        if has_token or re.search(r"\d", line):
            warnings.append("пропущена неоднозначная строка: " + line[:90])
    return segments, warnings


_OLGA_PREFIX = re.compile(r"^\s*ольга(?=$|[^\w])\s*[:,.—–-]?\s*", re.IGNORECASE)


def split_athlete_marker(text: str) -> tuple[bool, str]:
    marker = _OLGA_PREFIX.match(text)
    return (True, text[marker.end():]) if marker else (False, text)


def parse_workout(text: str) -> dict[str, Any]:
    """Возвращает упражнения, диагностические счётчики и предупреждения."""
    segments, warnings = _segments(text)
    exercises: list[dict[str, Any]] = []
    for segment in segments:
        exercise, warning = _parse_segment(segment)
        if warning:
            warnings.append(warning)
        if exercise:
            exercises.append(exercise)

    exact = sum(
        1 for exercise in exercises for item in exercise["sets"] if not item["estimated"]
    )
    estimated = sum(
        1 for exercise in exercises for item in exercise["sets"] if item["estimated"]
    )
    return {
        "exercises": exercises,
        "exact_sets": exact,
        "estimated_sets": estimated,
        "warnings": warnings[:8],
    }


def compact_set_summary(sets: list[dict[str, Any]]) -> str:
    """Короткая запись для Telegram-превью с объединением повторов."""
    chunks: list[str] = []
    for item in sets:
        reps = "отказ" if item["reps"] is None else str(item["reps"])
        token = f"{_display_number(item['weight'])}×{reps}"
        if item["estimated"]:
            token = "≈" + token
        if chunks and chunks[-1].split(" ×", 1)[0] == token:
            previous = chunks.pop()
            match = re.search(r" ×(\d+)$", previous)
            count = int(match.group(1)) + 1 if match else 2
            chunks.append(f"{token} ×{count}")
        else:
            chunks.append(token)
    return ", ".join(chunks)
