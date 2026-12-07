import json
import unittest
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from uuid import uuid4

from rev.business_context import ROOT, default_period, fiscal_year_start, last_complete_days, load_context
from scripts.generate_telecom_fixture import generate
from rev.app_store import decimal_value

TEMP_ROOT = Path(__file__).resolve().parent.parent / ".local/test-temp"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)


class DecimalTests(unittest.TestCase):
    def test_exact_values_and_invalid_inputs(self):
        self.assertEqual(decimal_value("0.1") + decimal_value("0.2"), Decimal("0.3"))
        self.assertEqual(decimal_value("12345678901234567890.1234567"), Decimal("12345678901234567890.1234567"))
        for value in (0.1, True, float("nan")):
            with self.subTest(value=value), self.assertRaises(TypeError):
                decimal_value(value)
        for value in ("NaN", "Infinity", "not a number"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decimal_value(value)


@contextmanager
def test_directory():
    path = (TEMP_ROOT / uuid4().hex).resolve()
    if path.parent != TEMP_ROOT.resolve():
        raise ValueError("Test directory escaped workspace")
    path.mkdir()
    try:
        yield path
    finally:
        for child in path.iterdir():
            child.unlink()
        path.rmdir()


class BusinessContextTests(unittest.TestCase):
    def test_package_is_synthetic_versioned_and_tamper_detected(self):
        context, version = load_context()
        self.assertTrue(context["synthetic"])
        self.assertIn(":", version)
        self.assertFalse(context["table"]["production_binding_approved"])
        with test_directory() as directory:
            target = Path(directory)
            for path in ROOT.glob("*.json"):
                (target / path.name).write_bytes(path.read_bytes())
            (target / "context.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "checksum"):
                load_context(target)

    def test_hand_calculated_decimal_oracles_and_null_distinction(self):
        cases = json.loads((ROOT / "reference_cases.json").read_text())["cases"]
        for case in cases:
            if "input_values" not in case:
                continue
            with self.subTest(case=case["name"]):
                values = [decimal_value(v) for v in case["input_values"] if v is not None]
                total = sum(values, Decimal(0)) if values else None
                self.assertEqual(total, decimal_value(case["expected_sum"]) if case["expected_sum"] else None)
                if "expected_display" in case:
                    self.assertEqual(format(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f"), case["expected_display"])
                if "nonnull_count" in case:
                    self.assertEqual(len(values), case["nonnull_count"])

    def test_default_period_fiscal_boundary_and_incomplete_month(self):
        self.assertEqual(default_period(date(2026, 12, 5), date(2026, 12, 3)),
                         (date(2026, 12, 1), date(2026, 12, 4)))
        self.assertEqual(fiscal_year_start(date(2026, 3, 31)), date(2025, 4, 1))
        self.assertEqual(fiscal_year_start(date(2026, 4, 1)), date(2026, 4, 1))
        with self.assertRaises(ValueError):
            default_period(date(2026, 12, 1), date(2026, 11, 30))
        with self.assertRaises(ValueError):
            default_period(date(2026, 12, 5), date(2026, 12, 5))

    def test_fixture_repeatable_unique_daily_grain_and_partial_day(self):
        with test_directory() as directory:
            path = Path(directory) / "data.jsonl"
            first = generate(path)
            data = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(first, generate(path))
        self.assertEqual(first["rows"], 4788)
        keys = {(r["revenue_date"], r["revn_type"], r["revn_subtype"], r["payment_type"]) for r in data}
        self.assertEqual(len(keys), len(data))
        missing = [r for r in data if r["net_revenue"] is None]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["revenue_date"], "2026-12-04")
        self.assertEqual(len({r["inserted_at"] for r in data}), 1)
        self.assertTrue(any(decimal_value(r["net_revenue"]) < 0 for r in data if r["net_revenue"]))

    def test_thirty_complete_days_are_inclusive(self):
        start, end = last_complete_days(date(2026, 12, 3))
        self.assertEqual(start, date(2026, 11, 4))
        self.assertEqual(end, date(2026, 12, 4))
        self.assertEqual((end - start).days, 30)



if __name__ == "__main__":
    unittest.main()
