#!/usr/bin/env python3
"""
Sync completed Atlas workouts to the Obsidian journal.

Two modes:
  --from-json FILE  Read workouts from pre-fetched JSON (server-side data)
  (default)         Refresh and read the server-side Atlas JSON via SSH

Usage:
  python3 scripts/export_obsidian.py                        # SSH mode
  python3 scripts/export_obsidian.py --from-json /tmp/w.json
  python3 scripts/export_obsidian.py --dry-run --from-json /tmp/w.json
"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

# Вольт вынесен из iCloud 12.12.2026. Старый путь оставлен запасным на случай отката.
VAULT_CANDIDATES = (
    Path.home() / "Vaults/Second Brain",
    Path.home() / "Desktop/Second Brain",
)
VAULT_DIR = next((p for p in VAULT_CANDIDATES if p.is_dir()), VAULT_CANDIDATES[0])
JOURNAL_DIR = VAULT_DIR / "Journal/Training"
SSH_HOST = "root@89.127.216.143"
REMOTE_EXPORT = "/opt/workout-obsidian/export.py"
REMOTE_JSON = "/opt/workout-obsidian/workouts.json"

# Выгруженный из iCloud файл выглядит обычным, но чтение блокируется навсегда:
# ограничиваем чтение таймером и не ждём замок дольше нескольких секунд.
VAULT_READ_TIMEOUT = 5
LOCK_WAIT_SECONDS = 5

MONTHS_RU = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель",
    5: "Май", 6: "Июнь", 7: "Июль", 8: "Август",
    9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}


def fetch_workouts_via_ssh():
    refresh = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=15", SSH_HOST, "python3", REMOTE_EXPORT],
        capture_output=True,
        text=True,
    )
    if refresh.returncode != 0:
        raise RuntimeError(f"Atlas export failed: {refresh.stderr.strip()}")
    result = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=15", SSH_HOST, "cat", REMOTE_JSON],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Atlas JSON fetch failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


HEADING = re.compile(
    r"^## Тренировка[ \t]+(\d+)[ \t]+[—–][ \t]+[^\r\n]+"
    r"[ \t]+\|[ \t]+(\d{1,2})\.(\d{2})\.(\d{4})[ \t]*\r?$",
    re.MULTILINE,
)
MANAGED = re.compile(
    r"^(?P<heading>[^\r\n]*)\r?\n"
    r"<!-- atlas-workout:(?P<id>[1-9][0-9]*) sha256:(?P<hash>[0-9a-f]{64}) -->\r?\n"
    r"(?P<body>.*?)^<!-- /atlas-workout -->\r?\n",
    re.MULTILINE | re.DOTALL,
)
MARKER = re.compile(r"^<!-- [/ ]*atlas-workout\b", re.MULTILINE)
SECTION_END = re.compile(r"^(?:---[ \t]*\r?$|#{1,2}[ \t])", re.MULTILINE)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)", re.MULTILINE)


@dataclass
class Entry:
    path: Path
    start: int
    end: int
    text: str
    number: int
    digest: str = ""


def mask_code_fences(text):
    """Hide headings and separators inside fenced examples without moving offsets."""
    start = None
    fence = ""
    pieces = []
    pos = 0
    for match in FENCE.finditer(text):
        run, tail = match.groups()
        if start is None:
            start, fence = match.start(), run
        elif run[0] == fence[0] and len(run) >= len(fence) and not tail.strip():
            pieces.append(text[pos:start])
            pieces.append(re.sub(r"[^\r\n]", " ", text[start:match.end()]))
            pos, start = match.end(), None
    if start is not None:
        raise ValueError("Незакрытый блок кода в журнале")
    pieces.append(text[pos:])
    return "".join(pieces)


class JournalUnavailable(RuntimeError):
    """Журнал не прочитан целиком: iCloud выгрузил файлы или чтение зависло."""


def _journal_read_timed_out(_signum, _frame):
    raise JournalUnavailable(
        f"чтение журнала не завершилось за {VAULT_READ_TIMEOUT} с: "
        "файл выгружен из iCloud или диск не отвечает"
    )


def read_journal_bytes(path):
    """Читает файл журнала, не зависая на выгруженном iCloud-файле.

    Пропускать нечитаемый файл нельзя: без него нумерация и проверка старых
    записей станут неверными. Поэтому синхронизация откладывается целиком.
    """
    info = path.stat()
    if info.st_size and not info.st_blocks:
        raise JournalUnavailable(
            f"{path.name}: файл выгружен из iCloud (0 физических блоков). "
            "Скачай его (brctl download) и повтори синхронизацию"
        )
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        return path.read_bytes()
    previous = signal.signal(signal.SIGALRM, _journal_read_timed_out)
    try:
        signal.setitimer(signal.ITIMER_REAL, VAULT_READ_TIMEOUT)
        return path.read_bytes()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def read_journals(journal_dir):
    originals, managed = {}, {}
    legacy = defaultdict(list)
    max_number = 0
    for path in sorted(journal_dir.glob("20*.md")):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"{path.name}: ожидался обычный файл журнала")
        content = read_journal_bytes(path)
        originals[path] = content
        text = content.decode("utf-8")
        visible = mask_code_fences(text)
        matches = list(MANAGED.finditer(visible))
        if len(list(MARKER.finditer(visible))) != 2 * len(matches):
            raise ValueError(f"{path.name}: повреждены границы блока АТЛАСА")
        managed_ranges = []
        for match in matches:
            workout_id = match["id"]
            if workout_id in managed:
                raise ValueError(f"{path.name}: повтор ID АТЛАСА {workout_id}")
            heading = HEADING.fullmatch(match["heading"])
            if heading is None:
                raise ValueError(f"{path.name}: граница блока АТЛАСА {workout_id} смещена")
            number = int(heading[1])
            body_start, body_end = match.span("body")
            owned = match["heading"] + "\n" + text[body_start:body_end]
            managed[workout_id] = Entry(
                path, match.start(), match.end(), owned, number, match["hash"]
            )
            managed_ranges.append(match.span())

        for heading in HEADING.finditer(visible):
            max_number = max(max_number, int(heading[1]))
            if any(start <= heading.start() < end for start, end in managed_ranges):
                continue
            day = date(int(heading[4]), int(heading[3]), int(heading[2]))
            end = SECTION_END.search(visible, heading.end())
            end = end.start() if end else len(text)
            legacy[day].append(Entry(
                path, heading.start(), end, text[heading.start():end], int(heading[1])
            ))
    return originals, managed, legacy, max_number


def month_header(day):
    return (
        f"# Тренировки — {MONTHS_RU[day.month]} {day.year}\n\n"
        "Тип сплита: **Legs / Грудь+Дельты+Трицепс / Back Full**  \n"
        "Тренировок за месяц: **0**  \n\n---\n"
    )


def format_sets(sets):
    parts = []
    i = 0
    while i < len(sets):
        weight, reps = sets[i]
        count = 1
        while i + count < len(sets) and sets[i + count] == [weight, reps]:
            count += 1
        w = weight if weight else "б/в"
        parts.append(f"{w}×{reps}×{count}" if count > 1 else f"{w}×{reps}")
        i += count
    return ", ".join(parts)


def single_line(value):
    return " ".join(value.splitlines())


def format_block(num, wo, wo_date):
    lines = [f"## Тренировка {num} — {single_line(wo['title'])} | {wo_date:%d.%m.%Y}", ""]
    if wo.get("gym"):
        lines += [f"**Зал:** {single_line(wo['gym'])}", ""]
    for i, ex in enumerate(wo["exercises"], 1):
        lines.append(f"{i}. {single_line(ex['name'])} — {format_sets(ex['sets'])}")
    notes = (wo.get("notes") or "").strip()
    if notes:
        if wo["exercises"]:
            lines.append("")
        lines.append("> [!note]- Исходный текст тренера")
        lines.extend("> " + line if line else ">" for line in notes.splitlines())
    return "\n".join(lines).rstrip() + "\n"


def block_hash(text):
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()


def mark_block(text, workout_id):
    heading, body = text.split("\n", 1)
    return (
        f"{heading}\n<!-- atlas-workout:{workout_id} sha256:{block_hash(text)} -->\n"
        f"{body}<!-- /atlas-workout -->\n"
    )


def preserve_legacy(text):
    lines = ["> [!note]- Прежняя запись из журнала"]
    lines.extend("> " + line if line else ">" for line in text.removesuffix("\n").split("\n"))
    return "\n" + "\n".join(lines) + "\n"


def replace_journal(path, original, updated):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".workout-", suffix=".tmp",
                                     delete=False) as temp:
        staged = Path(temp.name)
        try:
            if original is not None:
                os.fchmod(temp.fileno(), stat.S_IMODE(path.lstat().st_mode))
            temp.write(updated)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            if path.is_symlink() or (path.read_bytes() if path.exists() else None) != original:
                raise RuntimeError(f"{path.name}: журнал изменился во время синхронизации")
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def sync_journal(journal_dir, workouts, *, dry_run=False, legacy_bindings=None):
    if legacy_bindings is None:
        legacy_bindings = {}
    if not isinstance(legacy_bindings, dict) or any(
        not isinstance(workout_id, str) or not re.fullmatch(r"[1-9][0-9]*", workout_id)
        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        for workout_id, digest in legacy_bindings.items()
    ):
        raise ValueError("Некорректный файл привязок старых записей")
    if not isinstance(workouts, list):
        raise ValueError("Снимок АТЛАСА должен быть списком тренировок")
    snapshot = {}
    for wo in workouts:
        workout_id = str(wo["id"])
        if not re.fullmatch(r"[1-9][0-9]*", workout_id) or workout_id in snapshot:
            raise ValueError("Некорректный или повторный ID в снимке АТЛАСА")
        day = date.fromisoformat(wo["date"])
        title = wo["title"]
        if not 2000 <= day.year < 2100 or not isinstance(title, str) or not title.strip():
            raise ValueError(f"АТЛАС {workout_id}: некорректная дата или заголовок")
        if any(wo.get(field) is not None and not isinstance(wo[field], str)
               for field in ("gym", "notes")):
            raise ValueError(f"АТЛАС {workout_id}: зал и комментарии должны быть текстом")
        if not isinstance(wo["exercises"], list):
            raise ValueError(f"АТЛАС {workout_id}: ожидался список упражнений")
        for exercise in wo["exercises"]:
            if not isinstance(exercise["name"], str) or not isinstance(exercise["sets"], list):
                raise ValueError(f"АТЛАС {workout_id}: некорректное упражнение")
            for weight, reps in exercise["sets"]:
                if (not isinstance(weight, str) or single_line(weight) != weight
                        or type(reps) is not int):
                    raise ValueError(f"АТЛАС {workout_id}: некорректный подход")
        snapshot[workout_id] = day, wo

    originals, managed, legacy, number = read_journals(journal_dir)
    date_counts = Counter(day for day, _ in snapshot.values())
    replacements = defaultdict(list)
    additions = defaultdict(list)
    conflicts = []
    for workout_id, (day, wo) in snapshot.items():
        entry = managed.get(workout_id)
        if entry is not None:
            if block_hash(entry.text) != entry.digest:
                conflicts.append(f"{entry.path.name}: ручная правка блока АТЛАСА {workout_id}")
                continue
            updated = format_block(entry.number, wo, day)
            if block_hash(updated) != entry.digest:
                replacements[entry.path].append((entry.start, entry.end, mark_block(updated, workout_id)))
            continue

        matches = legacy.get(day, [])
        binding = legacy_bindings.get(workout_id)
        if matches or binding:
            if binding:
                # The evidence identifies the exact old block; a changed block must be reviewed again.
                matches = [item for item in matches if block_hash(item.text) == binding]
            if len(matches) != 1 or date_counts[day] != 1:
                reason = "привязка не подтверждена" if binding else "неоднозначная старая запись"
                conflicts.append(f"{day}: {reason} для АТЛАСА {workout_id}")
                continue
            entry = matches[0]
            updated = format_block(entry.number, wo, day)
            marked = mark_block(updated, workout_id)
            old = entry.text
            existing_prefix = updated.replace("\n", "\r\n") if "\r\n" in old else updated
            if old.startswith(existing_prefix):
                end = entry.start + len(existing_prefix)
            else:
                end = entry.end
                marked += preserve_legacy(old.replace("\r\n", "\n")) + "\n"
            replacements[entry.path].append((entry.start, end, marked))
            continue

        number += 1
        path = journal_dir / f"{day:%Y-%m}.md"
        additions[path].append((day, mark_block(format_block(number, wo, day), workout_id)))

    changed = 0
    for path in sorted(replacements.keys() | additions.keys()):
        original = originals.get(path)
        new_blocks = additions[path]
        text = original.decode("utf-8") if original is not None else month_header(new_blocks[0][0])
        first_break = re.search(r"\r?\n", text)
        newline = first_break[0] if first_break else "\n"
        for start, end, replacement in sorted(replacements[path], reverse=True):
            text = text[:start] + replacement.replace("\n", newline) + text[end:]
        if new_blocks:
            if text.rstrip().splitlines()[-1:] != ["---"]:
                text += newline * 2 + "---"
            text += newline * 2 + (newline + "---" + newline * 2).join(
                block.replace("\n", newline) for _, block in new_blocks
            ) + newline + "---" + newline
            visible = mask_code_fences(text)
            headings = list(HEADING.finditer(visible))
            prefix = text[:headings[0].start()]
            prefix = re.sub(
                r"^Тренировок за месяц: \*\*\d+\*\*(?=[ \t]*\r?$)",
                f"Тренировок за месяц: **{len(headings)}**",
                prefix, count=1, flags=re.MULTILINE,
            )
            text = prefix + text[headings[0].start():]
        if not dry_run:
            replace_journal(path, original, text.encode("utf-8"))
        changed += 1

    return changed, conflicts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--from-json", type=Path, metavar="FILE",
                        help="Read a local snapshot instead of refreshing it over SSH")
    parser.add_argument("--journal-dir", type=Path, default=JOURNAL_DIR,
                        help="Use another journal directory, for example a temporary copy")
    parser.add_argument("--legacy-bindings", type=Path, metavar="FILE",
                        help="Use reviewed Atlas ID to legacy block SHA-256 mappings")
    args = parser.parse_args()
    if args.dry_run and not args.from_json:
        parser.error("--dry-run requires --from-json")

    try:
        # Lock a regular file outside the synced vault across manual and launchd runs.
        lock_dir = Path.home() / "Library" / "Caches" / "workout-tracker"
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        journal_id = hashlib.sha256(os.fsencode(args.journal_dir.resolve())).hexdigest()
        fd = os.open(lock_dir / (journal_id + ".lock"),
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            mode = fcntl.LOCK_SH if args.dry_run else fcntl.LOCK_EX
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise JournalUnavailable(
                            "другая синхронизация уже идёт, повторю при следующем запуске"
                        )
                    time.sleep(0.5)
            workouts = (json.loads(args.from_json.read_text(encoding="utf-8"))
                        if args.from_json else fetch_workouts_via_ssh())
            bindings = (json.loads(args.legacy_bindings.read_text(encoding="utf-8"))
                        if args.legacy_bindings else {})
            changed, conflicts = sync_journal(
                args.journal_dir, workouts, dry_run=args.dry_run, legacy_bindings=bindings,
            )
        finally:
            os.close(fd)
    except JournalUnavailable as exc:
        print(f"Синхронизация отложена: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(f"Синхронизация остановлена: {exc}", file=sys.stderr)
        return 1
    for conflict in conflicts:
        print(f"Пропущено: {conflict}", file=sys.stderr)
    action = "К изменению" if args.dry_run else "Изменено"
    print(f"{action} файлов: {changed}. Конфликтов: {len(conflicts)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
