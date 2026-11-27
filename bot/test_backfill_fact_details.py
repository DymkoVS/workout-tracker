import importlib.util
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "backfill_fact_details", Path(__file__).with_name("backfill_fact_details.py")
)
backfill = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backfill)


class BackfillFactDetailsTests(unittest.TestCase):
    def test_only_nonempty_warning_free_parse_is_safe(self):
        self.assertTrue(backfill.safe_to_apply({"exercises": [{"name": "Тяга"}], "warnings": []}))
        self.assertFalse(backfill.safe_to_apply({"exercises": [], "warnings": []}))
        self.assertFalse(backfill.safe_to_apply({"exercises": [{"name": "Тяга"}], "text_only": ["50, 75, 100"]}))
        self.assertFalse(backfill.safe_to_apply({"exercises": [{"name": "Тяга"}], "warnings": ["сомнение"]}))


    def test_second_athlete_enrichment_is_pinned_to_the_source_and_session(self):
        item = backfill.parse_row({
            "id": 297, "date": "2026-11-18", "client_id": 8, "client_login": None,
            "label": "Тренировка", "gym": "", "source_system": "telegram-bot",
            "source_workout_id": "corrected", "source_text": "Ольга:\n1. Тяга 40×8×2",
        })
        env = {"ATLAS_CLIENT_LOGIN": "primary", "ATLAS_OLGA_CLIENT_ID": "8", "ATLAS_IMPORT_TOKEN": "test"}
        with patch.dict(os.environ, env, clear=True), patch.object(backfill, "load_dotenv"), patch.object(
            backfill.urllib.request, "urlopen", return_value=io.BytesIO(b'{"id":297,"state":"duplicate_source"}'),
        ) as call:
            backfill.import_item(item)
            body = json.loads(call.call_args.args[0].data)
        self.assertEqual((body["client_login"], body["client_id"], body["target_session_id"]),
                         ("primary", 8, 297))
        self.assertEqual(body["source_text"], item["source_text"])
        self.assertEqual(len(body["exercises"][0]["sets"]), 2)

    def test_backfill_uses_the_same_catalog_as_the_bot(self):
        row = {
            "id": 1, "date": "2026-11-26", "client_id": 8, "client_login": None,
            "label": "Тренировка", "gym": "", "source_system": "telegram-bot",
            "source_workout_id": "x", "source_text": "Ольга:\n1. Неизвестное 40×8",
        }
        self.assertFalse(backfill.parse_row(row, {"известное"})["safe"])
        self.assertTrue(backfill.parse_row(row, {"неизвестное"})["safe"])

    def test_unconfigured_owner_rejected_before_api_request(self):
        env = {"ATLAS_CLIENT_LOGIN": "primary", "ATLAS_IMPORT_TOKEN": "test"}
        with patch.dict(os.environ, env, clear=True), patch.object(backfill, "load_dotenv"), patch.object(
            backfill.urllib.request, "urlopen",
        ) as call:
            with self.assertRaisesRegex(ValueError, "Владелец"):
                backfill.import_item({"client_id": 8, "client_login": None})
            call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
