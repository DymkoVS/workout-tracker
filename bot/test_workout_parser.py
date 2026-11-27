import importlib.util
import unittest
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "workout_parser", Path(__file__).with_name("workout_parser.py")
)
parser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parser)


FULL_BODY_A = """Тренировка Full Body. После отпуска

1. Тяга вертикального блока 30×15, 40×12×2
2. Жим в рычаге на верх груди по 10×15, 15×12, 20×12
3. Сгибание сидя 36×15, 45×12, 54×10
4. Платформа +50×12, 100×10, 150×8-10
5. Разгибание сидя 40×12, 45×12, 50×10
6. Суперсерия: сведения в пек дэк 5-6×12×3
Пуловер в кроссовере широкий 5-6×12×3"""

FULL_BODY_B = """Тренировка Full Body после отпуска 2.

1. Разгибание сидя 35×15, 45×12, 54×10
2. Платформа +50×15, 100×12, 150×10, 200×8-10
3. Приведения 50×15, 59×15, 68×15
4. Жим в тренажёре на середину 32×15, 40×12, 50×8-10
5. Тяга в рычаге горизонт 2мя по 15×15, 30×12, 50×10
6. Суперсерия: отведения на зпд 4-5-6×12×3
/Разгибание из-за головы 4-5-6×12×3"""


class WorkoutParserTests(unittest.TestCase):
    def test_recent_full_body_a(self):
        got = parser.parse_workout(FULL_BODY_A)
        self.assertEqual([x["name"] for x in got["exercises"]], [
            "Тяга вертикального блока",
            "Жим в рычаге на верх груди",
            "Сгибание сидя",
            "Платформа",
            "Разгибание сидя",
            "сведения в пек дэк",
            "Пуловер в кроссовере широкий",
        ])
        self.assertEqual(sum(len(x["sets"]) for x in got["exercises"]), 21)
        self.assertEqual(got["exercises"][0]["sets"][1]["weight"], 40)
        self.assertEqual(got["exercises"][0]["sets"][2]["reps"], 12)
        self.assertFalse(got["exercises"][3]["sets"][-1]["estimated"])
        self.assertEqual(got["exercises"][3]["sets"][-1]["reps"], 8)
        self.assertIn("8–10", got["exercises"][3]["sets"][-1]["note"])

    def test_rub_unit_and_rep_range_have_explicit_rules(self):
        got = parser.parse_workout(
            "1. Жим в рычаге на верх груди по рублю ×15, по 2,5 + руб *12*3\n"
            "2. Разгибания на трицепс 18×15, 27*12-15",
            {"жим в рычаге на верх груди", "разгибания на трицепс"},
        )
        self.assertEqual(got["warnings"], [])
        self.assertEqual(got["text_only"], [])
        press = got["exercises"][0]["sets"]
        self.assertEqual([(s["weight"], s["reps"]) for s in press],
                         [(1, 15), (3.5, 12), (3.5, 12), (3.5, 12)])
        self.assertIn("на сторону", press[0]["note"])
        self.assertIn("1 кг", press[1]["note"])
        self.assertFalse(any(s["estimated"] for s in press))
        last = got["exercises"][1]["sets"][-1]
        self.assertEqual((last["weight"], last["reps"]), (27, 12))
        self.assertFalse(last["estimated"])
        self.assertIn("12–15", last["note"])
        self.assertIn("нижняя граница", last["note"])

    def test_plus_rub_without_per_is_a_weight(self):
        got = parser.parse_workout(
            "1. Жим в рычаге на верх груди 2,5 + руб×12",
            {"жим в рычаге на верх груди"},
        )
        self.assertEqual([(s["weight"], s["reps"]) for s in got["exercises"][0]["sets"]],
                         [(3.5, 12)])
        self.assertEqual(got["warnings"], [])

    def test_plus_rub_does_not_change_extra_plate_notation(self):
        got = parser.parse_workout("1. Платформа +50×12, 100×10")
        self.assertEqual([(s["weight"], s["reps"]) for s in got["exercises"][0]["sets"]],
                         [(50, 12), (100, 10)])
        self.assertIn("дополнительный вес", got["exercises"][0]["sets"][0]["note"])
        self.assertNotIn("рубль", got["exercises"][0]["sets"][0]["note"])

    def test_recent_full_body_b_and_superset_component(self):
        got = parser.parse_workout(FULL_BODY_B)
        self.assertEqual(len(got["exercises"]), 5)
        self.assertEqual(sum(len(x["sets"]) for x in got["exercises"]), 16)
        self.assertEqual(got["exercises"][4]["sets"][0]["weight"], 15)
        self.assertIn("/Разгибание из-за головы 4-5-6×12×3", got["text_only"])

    def test_bodyweight_slash_reps_and_non_kg_units(self):
        got = parser.parse_workout("""Тренировка 3. Задняя цепь.
1. Г/Э ягодичная б/в×15, +5×12×2
2. Сведения в бабке 25×15/12/15
3. Голени сидя +2 плюхи ×15×3""")
        self.assertEqual(len(got["exercises"]), 2)
        self.assertIsNone(got["exercises"][0]["sets"][0]["weight"])
        self.assertIn("2. Сведения в бабке 25×15/12/15", got["text_only"])
        self.assertIsNone(got["exercises"][1]["sets"][0]["weight"])
        self.assertIn("плюхи", got["exercises"][1]["sets"][0]["note"])
        self.assertIn("?×15", parser.compact_set_summary(got["exercises"][1]["sets"]))

    def test_accumulated_history_is_not_fabricated(self):
        got = parser.parse_workout("""Тренировка 2. Legs Full.
1. Разгибания сидя 22×12, 27×10×3. 26.02. 32×15, 40×15×2
2. Жим платформы +70×12, +100×12×3""")
        self.assertEqual([x["name"] for x in got["exercises"]], ["Жим платформы"])
        self.assertTrue(any("несколько дат" in warning for warning in got["warnings"]))

    def test_weight_line_belongs_to_previous_header(self):
        # Контракт 27.11.2026: веса следующей строкой относятся к упражнению выше.
        got = parser.parse_workout("""Тренировка 1. Квадры/голень.
1. Жим платформы 20-15-12-10-10-10
50, 75, 100, 150×3
2. Приведения 40×15, 50×15×3""")
        self.assertEqual([x["name"] for x in got["exercises"]], ["Жим платформы", "Приведения"])
        self.assertEqual(got["exercises"][0]["sets"][0]["weight"], 150)

    def test_ambiguous_notation_and_unknown_titles_preserved_in_source_order(self):
        unresolved = [
            "  2. Сведения в кроссовере 3к до 15×3 ",
            "3. Тяга 4х15",
            "4. Жим 15-12-10-10 40×10",
            "5. Суперсет с верхнего блока с канатном 4х15",
            "6. Неизвестное 25 кг×15",
            "7. Тяга 10 фишек ×12, 45×8",
            "8. Тяга 40×54×8-12×4",
            "9. Тяга 8-9-10×8-12",
            "10. Тяга 40×8. 11.01 50×8",
            "11. Тяга -40×8",
            "12. Отжимания от пола 12×3",
        ]
        known = {"сведения в кроссовере", "тяга", "жим", "отжимания от пола"}
        got = parser.parse_workout("\n".join(["1. Тяга 40×8", *unresolved]), known)
        # Контракт 27.11.2026: план повторов в названии больше не мешает разбору.
        self.assertEqual([e["name"] for e in got["exercises"]], ["Тяга", "Жим"])
        still_unresolved = [line for line in unresolved if line.strip() != "4. Жим 15-12-10-10 40×10"]
        self.assertEqual(got["text_only"], still_unresolved)

    def test_rep_plan_is_not_weight(self):
        got = parser.parse_workout(
            "1. Суперсерия: жим в тренажёре на верх груди 15-12-10-10. "
            "По 25×15, по 35×12, по 40×12×2"
        )
        self.assertEqual(len(got["exercises"]), 1)
        self.assertEqual(got["exercises"][0]["name"], "жим в тренажёре на верх груди")
        self.assertEqual([(s["weight"], s["reps"]) for s in got["exercises"][0]["sets"]],
                         [(25, 15), (35, 12), (40, 12), (40, 12)])

    def test_sets_times_reps_uses_plan_context(self):
        got = parser.parse_workout(
            "1. Суперсерия: жим 15-12-10-10/сведения с нижних блоков 4×12-15"
        )
        names = [e["name"] for e in got["exercises"]]
        self.assertIn("сведения с нижних блоков", names)
        sets = next(e for e in got["exercises"] if e["name"] == "сведения с нижних блоков")["sets"]
        self.assertEqual(len(sets), 4)
        self.assertTrue(all(s["weight"] is None and s["reps"] == 12 for s in sets))

    def test_weight_line_merges_into_named_header(self):
        got = parser.parse_workout("1. Тяга гантели к поясу\n25×15, 30×15, 32×15")
        self.assertEqual([e["name"] for e in got["exercises"]], ["Тяга гантели к поясу"])
        self.assertEqual(len(got["exercises"][0]["sets"]), 3)

    def test_superset_components_and_explicit_crunches(self):
        source = (
            "1. Суперсерия: Сведения в бабке 35×12/Пуловер в кроссовере 20×10\n"
            "2. Пресс: 3 по 20. Прямые скручивания без косых"
        )
        known = {"сведения в бабке", "пуловер в кроссовере", "прямые скручивания пресс"}
        got = parser.parse_workout(source, known)
        self.assertEqual([e["name"] for e in got["exercises"]],
                         ["Сведения в бабке", "Пуловер в кроссовере", "Прямые скручивания (пресс)"])
        self.assertEqual([s["reps"] for s in got["exercises"][-1]["sets"]], [20, 20, 20])
        self.assertEqual(got["text_only"], [source.splitlines()[0]])

    def test_catalog_normalization_uses_existing_atlas_keys(self):
        self.assertEqual(parser.normalize_exercise_name("  Отведения ЗПД в пек/дэк!"), "отведения зпд в пек дек")
        self.assertEqual(parser.normalize_exercise_name("Ма×и гантелей"), "ма и гантелей")
        data = parser.parse_workout("1. Отведения ЗПД в пек/дэк 25×12", {"отведения зпд в пек дек"})
        self.assertEqual(len(data["exercises"]), 1)

    def test_non_workout_text_has_no_details(self):
        got = parser.parse_workout("Владимир, завтра тренировка в 10 в Фит")
        self.assertEqual(got["exercises"], [])

    def test_multiplication_variants_are_accepted(self):
        got = parser.parse_workout(
            "1. Платформа 22×15, 27×15, 30*15, 36*12\n"
            "2. Тяга б/в*15, 20·12, 25•10, 30 X 8"
        )
        self.assertEqual([x["name"] for x in got["exercises"]], ["Платформа", "Тяга"])
        self.assertEqual([s["weight"] for s in got["exercises"][0]["sets"]],
                         [22, 27, 30, 36])
        self.assertEqual([s["weight"] for s in got["exercises"][1]["sets"]],
                         [None, 20, 25, 30])
        self.assertEqual(got["warnings"], [])

    def test_asterisk_is_not_confused_with_bullet(self):
        got = parser.parse_workout("• заметка\n1. Платформа 40×10")
        self.assertEqual([x["name"] for x in got["exercises"]], ["Платформа"])
        self.assertNotIn("• заметка", got["text_only"])
        self.assertEqual(got["warnings"], [])

    def test_context_lines_without_numbers_are_not_unparsed(self):
        got = parser.parse_workout("FitGround\nПосле отпуска\n1. Платформа 40×10")
        self.assertEqual([x["name"] for x in got["exercises"]], ["Платформа"])
        self.assertEqual(got["text_only"], [])

    def test_telegram_export_metadata_is_ignored(self):
        got = parser.parse_workout("""Telegram message6266 · 15 August 2026, 20:28:02 · Александра
Тренировка Full Body
1. Платформа 50×12, 100×10""")
        self.assertEqual(len(got["exercises"]), 1)
        self.assertEqual(got["warnings"], [])


if __name__ == "__main__":
    unittest.main()
