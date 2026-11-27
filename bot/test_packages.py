import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("WORKOUT_BOT_TEST", "1")

try:
    import packages
except ModuleNotFoundError:  # pragma: no cover
    from bot import packages


class PackagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = packages.connect(Path(self.tmp.name) / "p.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_no_package(self):
        self.assertEqual(packages.record_session(self.conn, "1", "2026-10-10")["state"], "no_package")

    def test_counts_warns_and_closes_on_last(self):
        packages.add_package(self.conn, 27500, 10, "2026-10-09 17:40")
        results = [packages.record_session(self.conn, str(i), f"2026-10-{10 + i:02d}") for i in range(10)]
        self.assertEqual([r["used"] for r in results], list(range(1, 11)))
        self.assertEqual([r["closed"] for r in results], [False] * 9 + [True])
        self.assertIsNone(packages.open_package(self.conn))
        self.assertEqual(packages.record_session(self.conn, "99", "2026-11-01")["state"], "no_package")

    def test_idempotent_by_session_id(self):
        packages.add_package(self.conn, 27500, 10, "2026-10-09 17:40")
        packages.record_session(self.conn, "7", "2026-10-10")
        again = packages.record_session(self.conn, "7", "2026-10-10")
        self.assertEqual((again["state"], again["used"]), ("already", 1))

    def test_overflow_goes_to_next_package(self):
        packages.add_package(self.conn, 27500, 1, "2026-10-09 17:40")
        packages.add_package(self.conn, 30000, 2, "2026-11-01 10:00")
        self.assertTrue(packages.record_session(self.conn, "1", "2026-10-10")["closed"])
        second = packages.record_session(self.conn, "2", "2026-11-02")
        self.assertEqual((second["used"], second["total"]), (1, 2))

    def test_active_packages_and_duplicate_session_are_scoped(self):
        primary = packages.add_package(self.conn, 100, 3, "2026-10-09")
        secondary = packages.add_package(self.conn, 200, 2, "2026-10-10", athlete=packages.OLGA)
        fail = packages.record_session(self.conn, "20", "2026-10-09", athlete=packages.OLGA)
        self.assertEqual(fail["state"], "no_package")
        a = packages.record_session(self.conn, "20", "2026-10-11")
        b = packages.record_session(self.conn, "21", "2026-10-11", athlete=packages.OLGA)
        retry = packages.record_session(self.conn, "20", "2026-10-11", athlete=packages.OLGA)
        self.assertEqual((a["package"]["id"], b["package"]["id"], retry["state"]),
                         (primary, secondary, "owner_conflict"))
        self.assertEqual(packages.used_count(self.conn, primary), 1)
        self.assertEqual(packages.used_count(self.conn, secondary), 1)
        self.assertEqual(packages.status_text(self.conn, str).count("Прошло 1 из 3"), 1)
        self.assertEqual(packages.status_text(self.conn, str, packages.OLGA).count("Прошло 1 из 2"), 1)

    def test_migration_keeps_all_existing_packages_and_charges_with_primary(self):
        path = Path(self.tmp.name) / "old.db"
        legacy = sqlite3.connect(path)
        legacy.executescript(
            """CREATE TABLE packages (
                id INTEGER PRIMARY KEY, paid_at TEXT, amount INTEGER, sessions_total INTEGER,
                receipt_path TEXT, closed_at TEXT
            );
            CREATE TABLE package_sessions (
                session_id TEXT PRIMARY KEY, package_id INTEGER, date TEXT, created_at TEXT
            );
            INSERT INTO packages VALUES(2,'2026-10-09',100,3,'receipt',NULL);
            INSERT INTO package_sessions VALUES('20',2,'2026-10-10','2026-10-10 13:00:00');"""
        )
        legacy.close()
        for _ in range(2):
            migrated = packages.connect(path)
            try:
                self.assertEqual(packages.open_package(migrated)["receipt_path"], "receipt")
                self.assertEqual(packages.used_count(migrated, 2), 1)
                self.assertIsNone(packages.last_package(migrated, packages.OLGA))
            finally:
                migrated.close()

    def test_payment_text_uses_last_amount_and_phone(self):
        packages.add_package(self.conn, 27500, 10, "2026-10-09 17:40")
        text = packages.payment_text(self.conn)
        self.assertIn("27 500 ₽", text)
        self.assertIn("+7 911 905-87-01", text)


if __name__ == "__main__":
    unittest.main()
