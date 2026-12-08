"""Local answer/provenance validation; no inference service is simulated."""
import unittest

from rev.answers import bind_answer, chart_spec, result_view


def result(**changes):
    return {"columns": ["service", "revenue", "change"], "column_types": ["text", "decimal", "decimal"],
            "column_units": ["", "KES", "percent"],
            "rows": [["voice", "12345678901234567890.1234567", None]],
            "period": "2026-11-01 through 2026-11-30", "watermark": "2026-12-05T04:00:00",
            "complete": True, **changes}


class AnswerTests(unittest.TestCase):
    def test_chart_rules_keep_complete_saved_values_and_separate_units(self):
        data = result(rows=[["voice","-2.125","3"],["data","9.75","6"]])
        self.assertEqual(chart_spec(data)["points"], [{"label":"voice","value":"-2.125"},{"label":"data","value":"9.75"}])
        self.assertEqual(chart_spec(data,2)["unit"],"percent")
        observed = chart_spec({**data, "complete": False, "execution_evidence": {"load_contract": {"mode": "observed"}}})
        self.assertFalse(observed["complete"])
        self.assertEqual(observed["points"], chart_spec(data)["points"])
        for changed in (dict(complete=False),dict(rows=[["voice","1","3"]]),dict(rows=[["voice","1","3"],["voice","2","4"]]),dict(rows=[["voice",None,"3"],["data","2","4"]])):
            with self.subTest(changed=changed),self.assertRaises(ValueError):
                chart_spec({**data,**changed})

    def test_exact_cell_binding_and_undefined_percentage(self):
        text = bind_answer("{{1:0:service}} revenue was {{1:0:revenue}}; change is {{1:0:change}}.", [result()])
        self.assertIn("KES 12,345,678,901,234,567,890.12", text)
        self.assertIn("not defined", text)
        self.assertIn("2026-11-01 through 2026-11-30", text)

    def test_rejects_unbound_numbers_and_invalid_references(self):
        for body in ("Revenue was 100.", "{{1:1:revenue}}", "{{2:0:revenue}}", "{{1:0:secret}}", "{{0:0:revenue}}"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                bind_answer(body, [result()])

    def test_saved_previous_provenance_and_incomplete_warning(self):
        text = bind_answer("Previously: {{previous:1:0:revenue}}.", [], [result(complete=False)])
        self.assertIn("no new database query", text)
        self.assertIn("not a complete total", text)
        with self.assertRaises(ValueError):
            bind_answer("{{previous:1:0:revenue}}", [result()])

    def test_preview_is_bounded_and_does_not_modify_saved_rows(self):
        data = result(rows=[["v" * 1000, "1.0000000", None] for _ in range(100)])
        preview = result_view(data, 1)
        self.assertTrue(preview["preview_only"])
        self.assertEqual(preview["total_rows"], 100)
        self.assertLess(len(preview["rows"]), 60)
        self.assertEqual(len(data["rows"]), 100)

    def test_different_load_watermarks_cannot_look_like_one_snapshot(self):
        text = bind_answer("First {{1:0:revenue}}; second {{2:0:revenue}}.",
                           [result(), result(watermark="2026-12-06T04:00:00")])
        self.assertIn("not a verified common snapshot", text)

    def test_follow_up_is_optional_question_not_an_automatic_action(self):
        self.assertIn("Next question: Compare the previous month?", bind_answer("Hello.", [], follow_up="Compare the previous month?"))
        with self.assertRaises(ValueError):
            bind_answer("Hello.", [], follow_up="Run another query")
