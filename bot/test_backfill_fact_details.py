import importlib.util
import unittest
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "backfill_fact_details", Path(__file__).with_name("backfill_fact_details.py")
)
backfill = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backfill)


class BackfillFactDetailsTests(unittest.TestCase):
    def test_only_nonempty_warning_free_parse_is_safe(self):
        self.assertTrue(backfill.safe_to_apply({"exercises": [{"name": "Тяга"}], "warnings": []}))
        self.assertFalse(backfill.safe_to_apply({"exercises": [], "warnings": []}))
        self.assertFalse(backfill.safe_to_apply({"exercises": [{"name": "Тяга"}], "warnings": ["сомнение"]}))


if __name__ == "__main__":
    unittest.main()
