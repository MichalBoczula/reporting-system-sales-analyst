"""Contract and failure cases using real, version-pinned Excel workbooks."""

import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator
from openpyxl import load_workbook

from reporting_system_sales_analyst import WorkbookError, analyze

DEPARTMENT = "Sales"
REFERENCE = Path(os.environ.get("RS_CONTRACT_DIR", ".reference/contracts/v1"))


class WorkbookAnalysisTest(unittest.TestCase):
    def setUp(self):
        with ZipFile(REFERENCE / "fixtures/h1-reference.zip") as archive:
            manifest = json.loads(archive.read("manifests/complete.json"))
            paths = [p for p in manifest["workbooks"] if p.startswith(DEPARTMENT + "/")]
            self.blobs = {(p, "fixture-r1"): archive.read(p) for p in [manifest["products"], *paths]}
        self.request = {
            "run_id": "test-run",
            "department": DEPARTMENT,
            "period": {"from_month": "2026-01", "through_month": "2026-06"},
            "comparison": {"from_month": "2025-01", "through_month": "2025-06"},
            "products": {"blob": manifest["products"], "version_id": "fixture-r1"},
            "workbooks": [{"blob": p, "version_id": "fixture-r1"} for p in paths],
        }

    def run_analysis(self):
        return analyze(self.request, lambda name, version: self.blobs[name, version])

    def edit(self, month, change):
        key = (f"{DEPARTMENT}/{DEPARTMENT}_{month}.xlsx", "fixture-r1")
        book = load_workbook(BytesIO(self.blobs[key]))
        change(book)
        result = BytesIO()
        book.save(result)
        book.close()
        self.blobs[key] = result.getvalue()

    def set_cell(self, sheet, cell, value):
        def change(book):
            book[sheet][cell] = value

        self.edit("2026-06", change)

    def test_handoff_matches_canonical_schema(self):
        result = self.run_analysis()
        schema = json.loads((REFERENCE / "handoffs.schema.json").read_text())
        Draft202012Validator({**schema, "$ref": "#/$defs/" + DEPARTMENT + "Output"}).validate(result.handoff)
        self.assertEqual(result.handoff["run_id"], "test-run")
        self.assertFalse(any(row["month"].endswith("-02") for row in result.handoff["rows"]))
        for row in result.handoff["rows"]:
            for evidence in row["evidence"]:
                self.assertIn((evidence["blob"], evidence["version_id"]), self.blobs)

    def test_missing_month_is_distinct_from_closed_zero(self):
        self.request["workbooks"].pop()
        with self.assertRaisesRegex(WorkbookError, "Missing " + DEPARTMENT + " months: 2026-06"):
            self.run_analysis()

    def test_rejects_duplicate_revision_and_draft(self):
        self.request["workbooks"].append(self.request["workbooks"][0])
        with self.assertRaisesRegex(WorkbookError, "duplicate or unexpected month"):
            self.run_analysis()
        self.request["workbooks"].pop()
        self.set_cell("Submission", "E2", "Draft")
        with self.assertRaisesRegex(WorkbookError, "closed"):
            self.run_analysis()

    def test_rejects_mismatched_controls(self):
        self.set_cell("ControlTotals", "A2", 999)
        with self.assertRaisesRegex(WorkbookError, "ControlTotals"):
            self.run_analysis()

    def test_reference_totals_and_returns(self):
        result = self.run_analysis()
        june = next(r for r in result.product_months if r["month"] == "2026-06")
        self.assertEqual((june["sold_units"], june["returned_units"], june["net_units"]), (14, 1, 13))
        self.assertEqual(june["net_revenue_pln"], 2510)
        self.assertEqual({e["row_id"] for e in june["evidence"]}, {"INV-4102-01", "INV-4118-01", "CR-0091-01"})
        for year, expected in (("2025", 8000), ("2026", 10510)):
            revenue = sum(r["net_revenue_pln"] for r in result.handoff["rows"] if r["month"][:4] == year)
            self.assertEqual(revenue, expected)

    def test_rankings_are_independent(self):
        def add_low_price_product(book):
            book["SalesLines"].append(["S-2", "2026-06-15", "P-1002", "Online", "Sale", 60, 1, 0, 60, None])
            book["ControlTotals"]["A2"] = 73
            book["ControlTotals"]["B2"] = 2570

        self.edit("2026-06", add_low_price_product)
        ranking = self.run_analysis().rankings["period"]
        self.assertEqual(ranking["by_net_units"], ["P-1002", "P-1001"])
        self.assertEqual(ranking["by_net_revenue"], ["P-1001", "P-1002"])

    def test_rejects_invalid_sign_duplicate_and_unknown_product(self):
        cases = (("F4", 1, "SalesLines"), ("A3", "INV-4102-01", "duplicate ID"), ("C2", "BAD", "unknown product"))
        for cell, value, message in cases:
            with self.subTest(cell=cell):
                original = self.blobs.copy()
                self.set_cell("SalesLines", cell, value)
                with self.assertRaisesRegex(WorkbookError, message):
                    self.run_analysis()
                self.blobs = original

    def test_fractional_pln_and_prior_period_return(self):
        def add_return(book):
            line = ["C-old", "2026-06-15", "P-1001", "Online", "Return", -1, 1.15, 0, -1.15, "older-sale"]
            book["SalesLines"].append(line)
            book["ControlTotals"]["A2"] = 12
            book["ControlTotals"]["B2"] = 2508.85

        self.edit("2026-06", add_return)
        self.assertEqual(self.run_analysis().handoff["rows"][-1]["net_revenue_pln"], 2508.85)
