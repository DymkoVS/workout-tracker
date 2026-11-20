import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from repair_workout_owner import repair


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.atlas = Path(tmp.name) / "atlas.db"
        self.ledger = Path(tmp.name) / "ledger.db"
        self.source = "Ольга\nИсходный текст для проверки"
        self.proof = SimpleNamespace(
            session_id=296, from_client=7, to_client=8, comment_id=50, slots=2, sets=3,
            package_id=2, package_total=10, remaining_used=2, date="2026-11-20",
            source_id="2026-11-20:example", source_sha256=hashlib.sha256(self.source.encode()).hexdigest(),
        )
        with closing(sqlite3.connect(self.atlas)) as db, db:
            db.executescript("""
                CREATE TABLE clients(id INTEGER PRIMARY KEY, trainer_id, archived);
                CREATE TABLE planned_sessions(id INTEGER PRIMARY KEY, client_id, date, status,
                    source_system, source_workout_id, mesocycle_id, meso_day_id, source_session_id, label);
                CREATE TABLE session_comments(id INTEGER PRIMARY KEY, planned_session_id, body,
                    import_system, import_source_id, import_kind);
                CREATE TABLE session_slots(id INTEGER PRIMARY KEY, planned_session_id, exercise_id);
                CREATE TABLE sets(id INTEGER PRIMARY KEY, session_slot_id, weight, reps, done);
                CREATE TABLE session_health_metrics(planned_session_id);
                CREATE TABLE session_feedback(planned_session_id);
                CREATE TABLE coach_decisions(planned_session_id, applied_to_session_id);
                INSERT INTO clients VALUES(7,1,0),(8,1,0);
                INSERT INTO planned_sessions VALUES(296,7,'2026-11-20','done','telegram-bot',
                    '2026-11-20:example',NULL,NULL,NULL,'Initial');
                INSERT INTO planned_sessions VALUES(295,7,'2026-11-18','done','telegram-bot',
                    'previous',NULL,NULL,NULL,'Previous');
                INSERT INTO session_slots VALUES(1,296,180),(2,296,190);
                INSERT INTO sets VALUES(1,1,50,8,1),(2,1,55,8,1),(3,2,60,5,1);
            """)
            db.execute("INSERT INTO session_comments VALUES(50,296,?,'telegram-bot','2026-11-20:example','fact')",
                       (self.source,))
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.executescript("""
                CREATE TABLE packages(id INTEGER PRIMARY KEY,sessions_total,closed_at);
                CREATE TABLE package_sessions(session_id TEXT PRIMARY KEY,package_id,date);
                INSERT INTO packages VALUES(2,10,NULL);
                INSERT INTO package_sessions VALUES('294',2,'2026-11-16'),
                                                   ('295',2,'2026-11-18'),('296',2,'2026-11-20');
            """)

    def query(self, path, sql):
        with closing(sqlite3.connect(path)) as db:
            return db.execute(sql).fetchall()

    def mutate_fixture(self, path, sql):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(sql)

    def call(self, *, apply=False):
        return repair(self.atlas, self.ledger, self.proof, apply=apply)[:3]

    def assert_original_owners(self):
        self.assertEqual(self.query(self.atlas, "SELECT id,client_id FROM planned_sessions ORDER BY id"),
                         [(295, 7), (296, 7)])
        self.assertEqual(self.query(self.ledger, "SELECT count(*) FROM package_sessions"), [(3,)])

    def test_preview_is_read_only_then_move_preserves_source_comment_slots_and_sets(self):
        prev = [p.read_bytes() for p in (self.atlas, self.ledger)]
        self.assertEqual(self.call(), (True, True, 3))
        self.assertEqual([p.read_bytes() for p in (self.atlas, self.ledger)], prev)
        self.assertEqual(self.call(apply=True), (True, True, 3))
        self.assertEqual(self.query(self.atlas, "SELECT id,client_id,date FROM planned_sessions ORDER BY id"),
                         [(295, 7, "2026-11-18"), (296, 8, "2026-11-20")])
        self.assertEqual(self.query(self.atlas, "SELECT id,planned_session_id,body FROM session_comments"),
                         [(50, 296, self.source)])
        self.assertEqual(self.query(self.atlas, "SELECT * FROM session_slots ORDER BY id"),
                         [(1, 296, 180), (2, 296, 190)])
        self.assertEqual(self.query(self.atlas, "SELECT weight,reps FROM sets ORDER BY id"),
                         [(50, 8), (55, 8), (60, 5)])
        self.assertEqual(self.query(self.ledger, "SELECT session_id FROM package_sessions ORDER BY session_id"),
                         [("294",), ("295",)])
        self.assertEqual(self.call(apply=True), (False, False, 2))

    def add_supplement(self):
        self.second_text = "Ольга\n1. Тяга 40×8×2\n2. Присед 50×8"
        proof = SimpleNamespace(
            comment_id=51, date="2026-11-18", source_id="2026-11-20:wrong-date",
            source_sha256=hashlib.sha256(self.second_text.encode()).hexdigest(),
        )
        with closing(sqlite3.connect(self.atlas)) as db, db:
            db.execute("INSERT INTO session_comments VALUES(51,296,?,'telegram-bot',?,'supplement')",
                       (self.second_text, proof.source_id))
        return proof

    def test_combined_repair_separates_comments_and_uses_only_one_charge(self):
        second = self.add_supplement()
        preview = repair(self.atlas, self.ledger, self.proof, split=second)
        self.assertEqual(preview, (True, True, 3, None))
        self.assert_original_owners()
        moved, uncharged, before, target = repair(
            self.atlas, self.ledger, self.proof, apply=True, split=second,
        )
        self.assertEqual((moved, uncharged, before), (True, True, 3))
        self.assertNotEqual(target, 296)
        corrected = second.date + ":" + hashlib.sha256(
            f"{second.date}\n{self.second_text}".encode(),
        ).hexdigest()[:32]
        self.assertEqual(self.query(self.atlas, "SELECT id,client_id,date,source_workout_id FROM planned_sessions ORDER BY id"), [
            (295, 7, "2026-11-18", "previous"), (296, 8, "2026-11-20", self.proof.source_id),
            (target, 8, "2026-11-18", corrected),
        ])
        self.assertEqual(self.query(self.atlas, "SELECT id,planned_session_id,body,import_kind FROM session_comments ORDER BY id"),
                         [(50, 296, self.source, "fact"), (51, target, self.second_text, "fact")])
        self.assertEqual(self.query(self.atlas, "SELECT planned_session_id FROM session_slots"), [(296,), (296,)])
        self.assertEqual(self.query(self.ledger, "SELECT session_id FROM package_sessions ORDER BY session_id"),
                         [("294",), ("295",)])
        self.assertEqual(repair(self.atlas, self.ledger, self.proof, apply=True, split=second),
                         (False, False, 2, target))

    def test_combined_repair_stops_if_second_workout_already_exists(self):
        second = self.add_supplement()
        self.mutate_fixture(self.atlas, """INSERT INTO planned_sessions VALUES
                            (297,8,'2026-11-18','done','telegram-bot','another',NULL,NULL,NULL,'Other')""")
        with self.assertRaisesRegex(ValueError, "исправленную дату"):
            repair(self.atlas, self.ledger, self.proof, apply=True, split=second)
        self.assertEqual(self.query(self.atlas, "SELECT planned_session_id FROM session_comments WHERE id=51"), [(296,)])
        self.assertEqual(self.query(self.ledger, "SELECT count(*) FROM package_sessions"), [(3,)])

    def test_combined_repair_stops_if_second_original_was_edited(self):
        second = self.add_supplement()
        self.mutate_fixture(self.atlas, "UPDATE session_comments SET body='different text' WHERE id=51")
        with self.assertRaisesRegex(ValueError, "отделяемого комментария"):
            repair(self.atlas, self.ledger, self.proof, apply=True, split=second)
        self.assert_original_owners()

    def test_combined_repair_rejects_partial_transaction_on_charge_error(self):
        second = self.add_supplement()
        self.mutate_fixture(self.ledger, """CREATE TRIGGER reject_delete BEFORE DELETE ON package_sessions
                            BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            repair(self.atlas, self.ledger, self.proof, apply=True, split=second)
        self.assert_original_owners()
        self.assertEqual(self.query(self.atlas, "SELECT planned_session_id FROM session_comments WHERE id=51"), [(296,)])

    def test_partial_move_is_resumable_and_supports_scoped_ledger(self):
        self.mutate_fixture(self.atlas, "UPDATE planned_sessions SET client_id=8 WHERE id=296")
        self.mutate_fixture(self.ledger, "ALTER TABLE packages ADD COLUMN athlete TEXT DEFAULT 'vladimir'")
        self.assertEqual(self.call(apply=True), (False, True, 3))
        self.assertEqual(self.call(), (False, False, 2))

    def test_partial_charge_reversal_is_resumable(self):
        self.mutate_fixture(self.ledger, "DELETE FROM package_sessions WHERE session_id='296'")
        self.assertEqual(self.call(apply=True), (True, False, 2))
        self.assertEqual(self.call(), (False, False, 2))

    def test_block_on_new_health_match_or_target_date(self):
        self.mutate_fixture(self.atlas, "INSERT INTO session_health_metrics VALUES(296)")
        with self.assertRaisesRegex(ValueError, "session_health_metrics"):
            self.call(apply=True)
        self.assert_original_owners()
        self.mutate_fixture(self.atlas, "DELETE FROM session_health_metrics")
        self.mutate_fixture(self.atlas, """INSERT INTO planned_sessions
                            VALUES(297,8,'2026-11-20','done','telegram-bot','another',NULL,NULL,NULL,'Another')""")
        with self.assertRaisesRegex(ValueError, "получателя"):
            self.call(apply=True)
        self.assertEqual(self.query(self.atlas, "SELECT client_id FROM planned_sessions WHERE id=296"), [(7,)])
        self.assertEqual(self.query(self.ledger, "SELECT count(*) FROM package_sessions"), [(3,)])

    def test_source_edits_and_unexpected_charge_counts_stop_repair(self):
        self.mutate_fixture(self.atlas, "UPDATE session_comments SET body='changed' WHERE id=50")
        with self.assertRaisesRegex(ValueError, "комментарий"):
            self.call(apply=True)
        self.assert_original_owners()
        self.proof.source_sha256 = hashlib.sha256(b"changed").hexdigest()
        self.mutate_fixture(self.ledger, "INSERT INTO package_sessions VALUES('298',2,'2026-11-20')")
        with self.assertRaisesRegex(ValueError, "Число списаний"):
            self.call(apply=True)
        self.assertEqual(self.query(self.atlas, "SELECT client_id FROM planned_sessions WHERE id=296"), [(7,)])

    def test_package_failure_rolls_back_atlas_move(self):
        self.mutate_fixture(self.ledger, """CREATE TRIGGER reject_delete BEFORE DELETE ON package_sessions
                            BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.call(apply=True)
        self.assert_original_owners()


if __name__ == "__main__":
    unittest.main()
