"""Консервативный разбор сообщений Александры с тренировками.

Парсер намеренно не пытается понимать любой свободный текст. Он извлекает
только нумерованные упражнения и явную запись вида ``вес×повторы[×подходы]``.
Диапазоны сохраняются в заметке без подстановки точного числа.
Исходное сообщение всегда остаётся в комментарии АТЛАСА.
"""

from __future__ import annotations

import re
from typing import Any


_NUMBER = r"\d+(?:[.,]\d+)?"
# Telegram приходит с разными знаками умножения: ×, x, х, *, ·, •, ✕.
_MULTIPLY = r"[×xхX*·•∗✕]"
_MULTIPLY_BETWEEN_DIGITS_RE = re.compile(rf"(?<=\d)\s*{_MULTIPLY}\s*(?=\d)")
_TOKEN_RE = re.compile(
    rf"""
    (?P<whole>
      (?:(?P<body>б\s*/\s*в|без\s+веса|собственн\w*\s+вес|пустая|по\s+рублю)
       |
       (?:(?P<per>по)\s+)?(?P<plus>\+)?
       (?P<wlo>{_NUMBER})
       (?:\s*(?:кг\s*)?[-–—]\s*(?P<whi>{_NUMBER})\s*(?:кг)?)?
       \s*(?P<unit>кг|к(?:уб(?:а|ов)?)?|плюх(?:а|и)?|зам(?:ок|ка|ков))?
       (?:\s*\+\s*(?P<add_rub>руб(?:ль|ля)?))?
      )
      \s*{_MULTIPLY}\s*
      (?:(?P<upto>до\s*)?(?P<rlo>\d+)(?:\s*[-–—]\s*(?P<rhi>\d+))?|(?P<failure>отказ\w*))

      (?:\s*(?:{_MULTIPLY}\s*(?P<count>\d+)|\(\s*(?P<count_paren>\d+)\s*\)))?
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
_INLINE_EXERCISE_SLASH_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])\s*/\s*(?=[A-Za-zА-Яа-яЁё])"
)
_SPACE_RE = re.compile(r"\s+")

# Контракт от 27.11.2026 (решение владельца): план повторов в названии —
# это подсказка по подходам, а не вес; веса следующей строкой принадлежат
# упражнению выше. «4×12-15» при наличии плана — 4 подхода по 12–15.
_REP_PLAN_RE = re.compile(r"(?<![\d.,])\d{1,2}(?:\s*[-–—]\s*\d{1,2})+(?![\d.,])")
_WEIGHT_LINE_WORDS_RE = re.compile(r"(?i)\b(?:по|кг|до|на|и|отказ|шт)\b")


def _strip_rep_plan(prefix: str) -> str:
    match = _REP_PLAN_RE.search(prefix)
    if not match:
        return prefix
    return prefix[:match.start()]


def _is_weight_line(line: str) -> bool:
    """Строка без названия упражнения: веса/повторы, возможно с «по», «кг»."""
    if _TELEGRAM_META_RE.match(line) or _NUMBERED_RE.match(line):
        return False
    remainder = _WEIGHT_LINE_WORDS_RE.sub(" ", line)
    if re.search(r"[A-Za-zА-Яа-яЁё]", remainder):
        return False
    return bool(_TOKEN_RE.search(line) or re.search(r"\d", line))


def _number(value: str) -> float:
    return float(value.replace(",", "."))


def _display_number(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return (f"{value:.2f}").rstrip("0").rstrip(".").replace(".", ",")


def _clean_name(raw: str) -> str:
    name = raw.strip(" \t/–—-:.;")
    name = re.sub(r"(?i)^супер\s*(?:серия|сет)\s*:\s*", "", name)
    name = re.sub(r"[💪🏻🚗🔐]+", "", name)
    return _SPACE_RE.sub(" ", name).strip(" \t/–—-:.;")


def _range_text(lo: str, hi: str | None) -> str:
    return lo if not hi else f"{lo}–{hi}"


def normalize_exercise_name(name: str) -> str:
    """Та же нормализация ключей, что в АТЛАСЕ (coaching.NormalizeExerciseName)."""
    separators = dict.fromkeys("-–—/\\×x·|", " ")
    punctuation = dict.fromkeys(".,;:()\"'«»!?*+")
    name = name.lower().translate(str.maketrans({**separators, **punctuation, "ё": "е", "э": "е"}))
    return " ".join(name.split())


def _parse_token(match: re.Match[str]) -> list[dict[str, Any]] | None:
    source = _SPACE_RE.sub(" ", match.group("whole")).strip()
    body = (match.group("body") or "").casefold()
    unit = (match.group("unit") or "").casefold()
    weight = None
    reps = None
    notes: list[str] = []
    if body:
        if body == "по рублю":
            # «Рубль» — блин 1 кг, запись всегда на одну сторону рычага.
            weight = 1.0
            notes.append("«рубль» = 1 кг на сторону")
        else:
            notes.append(f"вес: {body}")
    elif unit and unit != "кг":
        notes.append(f"вес в условных единицах: {source}")
    elif match.group("whi"):
        notes.append("диапазон веса " + _range_text(match.group("wlo"), match.group("whi")))
    else:
        weight = _number(match.group("wlo"))
        if not 0 < weight <= 1000:
            return None
        if match.group("add_rub"):
            # «2,5 + руб» = 2,5 кг + блин 1 кг, тоже на сторону.
            weight += 1.0
            notes.append("«рубль» = 1 кг на сторону")
    if match.group("per"):
        notes.append("вес указан на сторону/в руку")
    if match.group("plus"):
        notes.append("указан дополнительный вес")

    if match.group("failure"):
        notes.append("до отказа")
    elif match.group("upto"):
        notes.append(f"до {match.group('rlo')} повторов")
    elif match.group("rhi"):
        # Диапазон повторов записывается нижней границей; верхняя остаётся в заметке.
        reps = int(match.group("rlo"))
        if not 0 < reps <= 500:
            return None
        notes.append(
            "диапазон повторов " + _range_text(match.group("rlo"), match.group("rhi"))
            + "; записана нижняя граница"
        )
    else:
        reps = int(match.group("rlo"))
        if not 0 < reps <= 500:
            return None

    count = int(match.group("count") or match.group("count_paren") or "1")
    if not 1 <= count <= 8:
        return None
    return [{
        "weight": weight, "reps": reps, "note": "; ".join(notes),
        "notation": source, "estimated": bool(
            match.group("whi") or match.group("upto")
            or match.group("failure") or (unit and unit != "кг")
        ),
    } for _ in range(count)]


def _parse_segment(
    segment: str, known_names: set[str] | None, plan: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    # Явно названное упражнение и недвусмысленная запись «подходы по повторы».
    crunches = re.fullmatch(r"пресс:\s*(\d+) по (\d+)\.\s*прямые скручивания без косых\.?", segment, re.I)
    if crunches:
        segment = f"Прямые скручивания (пресс) б/в×{crunches[2]}×{crunches[1]}"

    if _DATE_MARKER_RE.search(segment):
        return None, "несколько дат/версий в строке"
    matches = list(_TOKEN_RE.finditer(segment))
    if not matches:
        return None, "не разобраны подходы"

    prefix = _strip_rep_plan(segment[:matches[0].start()])
    prefix = re.sub(r"(?i)\s+по\s*$", "", prefix)
    name = _clean_name(prefix)
    if (
        not name or prefix.endswith("-") or re.match(r"супер|трисет|дропсет", name, re.I)
        or re.search(r"\d", re.sub(r"\b2мя\b", "", prefix, flags=re.I))
        or (known_names is not None and normalize_exercise_name(name) not in known_names)
    ):
        return None, "неоднозначное название или начало строки"

    previous = matches[0].end()
    for match in matches[1:]:
        if not re.fullmatch(r"[\s,;.]+", segment[previous:match.start()]):
            return None, "неоднозначная запись подходов"
        previous = match.end()
    if not re.fullmatch(r"[\s,;.]*", segment[previous:]):
        return None, "неоднозначная запись подходов"
    sets: list[dict[str, Any]] = []
    warning = None
    for match in matches:
        # «4×12-15» при известном плане — 4 подхода по 12–15, а не 4 кг.
        if plan and match.group("rhi") and not match.group("unit") and not match.group("count"):
            count = _number(match.group("wlo"))
            if count.is_integer() and 1 <= int(count) <= 8:
                for _ in range(int(count)):
                    sets.append({
                        "weight": None,
                        "reps": int(match.group("rlo")),
                        "note": "план " + _range_text(match.group("rlo"), match.group("rhi"))
                                + "; вес не указан",
                        "notation": _SPACE_RE.sub(" ", match.group("whole")).strip(),
                        "estimated": True,
                    })
                continue
        # shortcut: пары вроде 4×15 оставляем в тексте до подтверждения формата.
        if (
            not any(match.group(k) for k in (
                "body", "unit", "per", "plus", "whi", "count", "count_paren", "add_rub",
            ))
            and _number(match.group("wlo")) <= 12
        ):
            warning = "вес или число подходов"
            continue
        parsed = _parse_token(match)
        if not parsed:
            return None, "числа вне допустимого диапазона"
        sets.extend(parsed)
    if len(sets) > 8:
        return None, "слишком много вариантов в одной строке"
    if not sets:
        return None, warning
    return {"name": name, "sets": sets}, warning


def _segments(lines: list[str]) -> tuple[list[tuple[str, int, str | None]], set[int]]:
    segments: list[tuple[str, int, str | None]] = []
    text_only: set[int] = set()
    current_superset = False
    for index, original in enumerate(lines):
        line = _MULTIPLY_BETWEEN_DIGITS_RE.sub("×", original).replace("✕", "×")
        line = _SPACE_RE.sub(" ", line).strip()
        if not line or _TELEGRAM_META_RE.match(line) or line.casefold().startswith("тренировк"):
            continue
        numbered = _NUMBERED_RE.match(line)
        if numbered:
            content = numbered.group(2).strip()
            parts = [part for part in _INLINE_EXERCISE_SLASH_RE.split(content) if part.strip()]
            plan_match = _REP_PLAN_RE.search(content)
            plan = plan_match.group(0) if plan_match else None
            segments.extend((part, index, plan) for part in parts)
            current_superset = bool(re.match(r"супер\s*(?:сет|серия)\s*:", content, re.I))
            if "супер" in content.casefold():
                text_only.add(index)
            continue

        if line.startswith("/") or (current_superset and _TOKEN_RE.search(line)
                                    and re.match(r"^[A-Za-zА-Яа-яЁё]", line)):
            plan_match = _REP_PLAN_RE.search(line)
            segments.append((line.lstrip("/ "), index, plan_match.group(0) if plan_match else None))
            continue

        # В исходнике остаются только строки с числами: зал, заголовок и
        # пояснения без цифр не являются неразобранными подходами.
        if re.search(r"\d", line):
            text_only.add(index)
    return segments, text_only


_OLGA_PREFIX = re.compile(r"^\s*ольга(?=$|[^\w])\s*[:,.—–-]?\s*", re.IGNORECASE)


def split_athlete_marker(text: str) -> tuple[bool, str]:
    marker = _OLGA_PREFIX.match(text)
    return (True, text[marker.end():]) if marker else (False, text)


def parse_workout(text: str, known_names: set[str] | None = None) -> dict[str, Any]:
    """Разбирает однозначные подходы, остальное оставляет в исходных строках."""
    lines = text.splitlines()
    segments, text_only = _segments(lines)
    # «1. Тяга гантели к поясу» и веса следующей строкой — одно упражнение.
    merged: list[tuple[str, int, str | None]] = []
    for segment, index, plan in segments:
        if not _TOKEN_RE.search(segment) and index + 1 < len(lines):
            raw_next = lines[index + 1]
            next_line = _SPACE_RE.sub(
                " ", _MULTIPLY_BETWEEN_DIGITS_RE.sub("×", raw_next).replace("✕", "×")
            ).strip()
            if _is_weight_line(next_line):
                segment = f"{segment} {next_line}".strip()
                text_only.discard(index + 1)
        merged.append((segment, index, plan))
    segments = merged
    warnings: list[str] = []
    exercises: list[dict[str, Any]] = []
    for segment, index, plan in segments:
        exercise, warning = _parse_segment(segment, known_names, plan)
        if warning:
            warnings.append(warning)
        # АТЛАС принимает до 30 упражнений. Длинный исходник сохраняется целиком.
        if exercise and len(exercises) < 30:
            exercises.append(exercise)
            if any(s["estimated"] for s in exercise["sets"]):
                text_only.add(index)
        elif exercise:
            text_only.add(index)
        if warning:
            text_only.add(index)
    estimated = sum(s["estimated"] for e in exercises for s in e["sets"])
    return {
        "exercises": exercises,
        "exact_sets": sum(len(e["sets"]) for e in exercises) - estimated,
        "estimated_sets": estimated,
        "warnings": warnings,
        "text_only": [lines[i] for i in sorted(text_only)],
    }


def compact_set_summary(sets: list[dict[str, Any]]) -> str:
    """Короткая запись для Telegram-превью с объединением повторов."""
    chunks: list[str] = []
    for item in sets:
        reps = "?" if item["reps"] is None else str(item["reps"])
        if item["weight"] is None:
            weight = "?" if item["estimated"] else "б/в"
        else:
            weight = _display_number(item["weight"])
        token = f"{weight}×{reps}"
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
