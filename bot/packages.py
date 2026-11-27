"""Учёт оплаченных пакетов тренировок с тренером.

Отдельная SQLite рядом с ботом (АТЛАС не трогаем). Пакет — оплата N тренировок;
тренировка из пакета — выполненная сессия АТЛАСа, которую пользователь отметил
«с тренером». Платёжные данные лежат только на сервере.

CLI (заведение пакета по квитанции):
    python3 packages.py add 27500 10 --paid-at "2026-10-09 17:40" --receipt /путь/к.pdf
    python3 packages.py status --athlete vladimir
"""

import argparse
import os
import sqlite3
from datetime import datetime
from pathlib import Path

_DIR = Path(__file__).parent
DB_PATH = Path(os.getenv("WORKOUT_PACKAGES_DB", str(_DIR / "packages.db")))
TRAINER_NAME = os.getenv("TRAINER_NAME", "Александра Рафаиловна А.")
TRAINER_PHONE = os.getenv("TRAINER_PHONE", "+79119058701")
TRAINER_BANK = os.getenv("TRAINER_BANK", "ВТБ")

VLADIMIR = "vladimir"
OLGA = "olga"
ATHLETES = (VLADIMIR, OLGA)
OLGA_PAID_USAGE = "/paid olga ГГГГ-ММ-ДД СУММА КОЛ-ВО"

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paid_at TEXT NOT NULL,
    amount INTEGER NOT NULL,
    sessions_total INTEGER NOT NULL,
    receipt_path TEXT NOT NULL DEFAULT '',
    closed_at TEXT,
    athlete TEXT NOT NULL DEFAULT 'vladimir' CHECK (athlete IN ('vladimir', 'olga'))
);
CREATE TABLE IF NOT EXISTS package_sessions (
    session_id TEXT PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id),
    date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    new = not path.exists()
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        if new:
            os.chmod(path, 0o600)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(packages)")}
            if "athlete" not in columns:
                # Before this migration the ledger had only Vladimir's packages.
                conn.execute("ALTER TABLE packages ADD COLUMN athlete TEXT NOT NULL "
                             "DEFAULT 'vladimir' CHECK (athlete IN ('vladimir', 'olga'))")
    except Exception:
        conn.close()
        raise
    return conn


def add_package(
    conn: sqlite3.Connection, amount: int, sessions_total: int, paid_at: str, receipt_path: str = "",
    *, athlete: str = VLADIMIR,
) -> int:
    payment_date = datetime.fromisoformat(paid_at)
    if amount <= 0 or sessions_total <= 0 or not paid_at.startswith(payment_date.date().isoformat()):
        raise ValueError("positive amount, session count and ISO payment date are required")
    cur = conn.execute(
        "INSERT INTO packages (paid_at, amount, sessions_total, receipt_path, athlete) VALUES (?,?,?,?,?)",
        (paid_at, amount, sessions_total, receipt_path, athlete),
    )
    conn.commit()
    return int(cur.lastrowid)


def open_package(
    conn: sqlite3.Connection, athlete: str = VLADIMIR, *, on_date: str | None = None,
) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM packages WHERE athlete=? AND closed_at IS NULL
           AND (? IS NULL OR substr(paid_at,1,10)<=?) ORDER BY paid_at,id LIMIT 1""",
        (athlete, on_date, on_date),
    ).fetchone()


def last_package(conn: sqlite3.Connection, athlete: str = VLADIMIR) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM packages WHERE athlete=? ORDER BY paid_at DESC,id DESC LIMIT 1", (athlete,),
    ).fetchone()


def used_count(conn: sqlite3.Connection, package_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM package_sessions WHERE package_id=?", (package_id,)
    ).fetchone()[0]


def package_dates(conn: sqlite3.Connection, package_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT date FROM package_sessions WHERE package_id=? ORDER BY date, created_at",
        (package_id,),
    ).fetchall()
    return [r["date"] for r in rows]


def charged_package(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT p.* FROM packages p JOIN package_sessions s ON s.package_id=p.id WHERE s.session_id=?",
        (session_id,),
    ).fetchone()


def record_session(
    conn: sqlite3.Connection, session_id: str, date: str, *, athlete: str = VLADIMIR,
) -> dict:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = charged_package(conn, session_id)
        if existing is not None:
            if existing["athlete"] != athlete:
                return {"state": "owner_conflict"}
            return {
                "state": "already", "package": existing, "closed": existing["closed_at"] is not None,
                "used": used_count(conn, existing["id"]), "total": existing["sessions_total"],
            }
        pkg = open_package(conn, athlete, on_date=date)
        if pkg is None:
            return {"state": "no_package"}
        conn.execute(
            "INSERT INTO package_sessions (session_id, package_id, date) VALUES (?,?,?)",
            (session_id, pkg["id"], date),
        )
        used = used_count(conn, pkg["id"])
        closed = used >= pkg["sessions_total"]
        if closed:
            conn.execute("UPDATE packages SET closed_at=CURRENT_TIMESTAMP WHERE id=?", (pkg["id"],))
        return {
            "state": "recorded", "package": pkg, "closed": closed,
            "used": used, "total": pkg["sessions_total"],
        }


def fmt_money(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " ₽"


def fmt_phone(phone: str = TRAINER_PHONE) -> str:
    d = "".join(ch for ch in phone if ch.isdigit())
    if len(d) == 11:
        return f"+{d[0]} {d[1:4]} {d[4:7]}-{d[7:9]}-{d[9:11]}"
    return phone


def payment_text(conn: sqlite3.Connection) -> str:
    last = last_package(conn)
    amount = fmt_money(last["amount"]) if last else "сумму уточни у тренера"
    return (
        f"💳 <b>Оплатить: {amount}</b>\n"
        f"Перевод по номеру (СБП): <code>{fmt_phone()}</code>\n"
        f"{TRAINER_NAME}, {TRAINER_BANK}"
    )


def status_text(conn: sqlite3.Connection, fmt_date, athlete: str = VLADIMIR) -> str:
    pkg = open_package(conn, athlete)
    if pkg is None:
        last = last_package(conn, athlete)
        if athlete == OLGA:
            state = "Пакет Ольги пока не заведён." if last is None else "Пакет Ольги закончился."
            return f"{state}\nУкажи фактическую оплату: {OLGA_PAID_USAGE}"
        if last is None:
            return "Пакетов оплат пока нет. Завести: /paid СУММА [КОЛ-ВО]"
        return "Оплаченных тренировок не осталось.\n\n" + payment_text(conn)
    used = used_count(conn, pkg["id"])
    total = pkg["sessions_total"]
    label = "Пакет Ольги" if athlete == OLGA else "Пакет"
    lines = [
        f"📦 <b>{label} от {fmt_date(pkg['paid_at'][:10])}</b>: {fmt_money(pkg['amount'])}",
        f"Прошло {used} из {total}, осталось {total - used}.",
    ]
    for i, d in enumerate(package_dates(conn, pkg["id"]), 1):
        lines.append(f"{i}. {fmt_date(d)}")
    return "\n".join(lines)


def _cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add")
    add.add_argument("amount", type=int)
    add.add_argument("sessions", type=int)
    add.add_argument("--paid-at", required=True, help="YYYY-MM-DD HH:MM (МСК)")
    add.add_argument("--receipt", default="")
    status = sub.add_parser("status")
    for command in (add, status):
        command.add_argument("--athlete", choices=ATHLETES, default=VLADIMIR)
    args = parser.parse_args()
    conn = connect()
    try:
        if args.cmd == "add":
            pid = add_package(conn, args.amount, args.sessions, args.paid_at, args.receipt,
                              athlete=args.athlete)
            print(f"package {pid} added")
        for row in conn.execute("SELECT * FROM packages WHERE athlete=? ORDER BY id", (args.athlete,)):
            print(dict(row), "used:", used_count(conn, row["id"]))
    finally:
        conn.close()


if __name__ == "__main__":
    _cli()
