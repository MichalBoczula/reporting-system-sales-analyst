"""Reconcile posted Sales lines and construct the Finance handoff."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from .workbooks import BlobReader, WorkbookError, money, months, reconcile, records, submissions


@dataclass
class SalesTotals:
    sold: int = 0
    returned: int = 0
    revenue: Decimal = Decimal(0)
    evidence: list[dict] = field(default_factory=list)

    @property
    def net_units(self):
        return self.sold - self.returned


@dataclass
class SalesAnalysis:
    handoff: dict
    product_months: list[dict]
    rankings: dict


def apply_line(total, row, ref):
    line = row["line_id"]
    quantity = row["quantity"]
    expected = quantity * row["unit_price_pln"] - row["discount_pln"]
    if expected != row["net_revenue_pln"]:
        raise WorkbookError(f"SalesLines {line}: net revenue does not match signed line arithmetic")
    if row["entry_type"] == "Sale":
        total.sold += quantity
    else:
        total.returned -= quantity
    total.revenue += expected
    total.evidence.append({**ref, "sheet": "SalesLines", "row_id": line})


def rankings(buckets, window):
    included = months(window)
    units = Counter()
    revenue = Counter()
    for (month, product), totals in buckets.items():
        if month in included:
            units[product] += totals.net_units
            revenue[product] += totals.revenue
    return {
        "by_net_units": sorted(units, key=lambda p: (-units[p], p)),
        "by_net_revenue": sorted(revenue, key=lambda p: (-revenue[p], p)),
    }


def analyze(request: dict, read_blob: BlobReader) -> SalesAnalysis:
    """Resolve immutable blob versions through read_blob(name, version_id)."""
    buckets = defaultdict(SalesTotals)
    posted = {}
    credits = []
    for ref, book, month, products, seen in submissions(request, read_blob, "Sales"):
        totals = Counter()
        for row in records(book, "SalesLines", "line_id", "posting_date", month, products, seen):
            product = row["product_id"]
            apply_line(buckets[month, product], row, ref)
            posted[row["line_id"]] = (row["entry_type"], product)
            if row["entry_type"] == "Return":
                credits.append((row["line_id"], row["original_line_id"], product))
            totals["net_units"] += row["quantity"]
            totals["net_revenue_pln"] += row["net_revenue_pln"]
        reconcile(book, "Sales", totals)
    for credit, original, product in credits:
        if original in posted and posted[original] != ("Sale", product):
            raise WorkbookError(f"SalesLines {credit}: invalid original sale {original}")
    rows = []
    details = []
    for (month, product), total in sorted(buckets.items()):
        row = {
            "month": month,
            "product_id": product,
            "net_units": total.net_units,
            "net_revenue_pln": money(total.revenue),
            "evidence": total.evidence,
        }
        rows.append(row)
        details.append({**row, "sold_units": total.sold, "returned_units": total.returned})
    return SalesAnalysis(
        {"run_id": request["run_id"], "rows": rows},
        details,
        {key: rankings(buckets, request[key]) for key in ("period", "comparison")},
    )
