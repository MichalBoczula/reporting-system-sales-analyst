"""Read the pinned v1 workbooks used by this specialist."""

import json
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from importlib.resources import files
from io import BytesIO

from jsonschema import Draft202012Validator
from openpyxl import load_workbook


class WorkbookError(ValueError):
    """The supplied run or a source workbook violates the reporting contract."""


def validators(filename):
    schema = json.loads(files(__package__).joinpath(filename).read_text(encoding="utf-8"), parse_float=Decimal)
    return {key: Draft202012Validator({**schema, "$ref": f"#/$defs/{key}"}) for key in schema["$defs"]}


SHEETS = validators("workbooks.schema.json")
NODES = validators("handoffs.schema.json")
CENT = Decimal("0.01")
BlobReader = Callable[[str, str], bytes]


def validate(validator, data, location):
    error = next(validator.iter_errors(data), None)
    if error:
        raise WorkbookError(f"{location}: {error.json_path}: {error.message}")


def months(window):
    first = date.fromisoformat(window["from_month"] + "-01")
    last = date.fromisoformat(window["through_month"] + "-01")
    if last < first:
        raise WorkbookError("Reporting window ends before it starts")
    index = first.year * 12 + first.month - 1
    stop = last.year * 12 + last.month
    return {f"{i // 12:04}-{i % 12 + 1:02}" for i in range(index, stop)}


@contextmanager
def workbook(ref, read_blob):
    book = load_workbook(BytesIO(read_blob(ref["blob"], ref["version_id"])), read_only=True, data_only=True)
    try:
        yield book
    finally:
        book.close()


def rows(book, sheet, kind=None):
    if sheet not in book:
        raise WorkbookError(f"Missing sheet {sheet}")
    validator = SHEETS[kind or sheet]
    definition = validator.schema["$defs"][kind or sheet]
    records = iter(book[sheet].values)
    header = next(records, ())
    if len(header) != len(set(header)) or set(header) != set(definition["properties"]):
        raise WorkbookError(f"{sheet}: expected columns {list(definition['properties'])}")
    for number, cells in enumerate(records, 2):
        if all(value is None for value in cells):
            continue
        row = dict(zip(header, cells, strict=True))
        for key, value in row.items():
            field = definition["properties"][key]
            if field.get("format") == "date":
                if isinstance(value, datetime):
                    value = value.date()
                if isinstance(value, date):
                    value = value.isoformat()
                try:
                    if date.fromisoformat(value).isoformat() != value:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise WorkbookError(f"{sheet} row {number}: invalid {key}") from exc
                row[key] = value
            elif field.get("type") == "number" and type(value) in (float, int):
                row[key] = Decimal(str(value))
        validate(validator, row, f"{sheet} row {number}")
        yield row


def single(book, sheet, kind=None):
    records = list(rows(book, sheet, kind))
    if len(records) != 1:
        raise WorkbookError(f"{sheet}: expected exactly one record")
    return records[0]


def check_id(seen, sheet, value):
    values = seen.setdefault(sheet, set())
    if value in values:
        raise WorkbookError(f"{sheet}: duplicate ID {value}")
    values.add(value)


def submissions(request, read_blob: BlobReader, department) -> Iterator:
    validate(NODES[department + "Input"], request, "run input")
    required = months(request["period"]) | months(request["comparison"])
    seen = {}
    received = set()
    with workbook(request["products"], read_blob) as products_book:
        for product in rows(products_book, "Products"):
            check_id(seen, "Products", product["product_id"])
    products = seen.get("Products", set())
    for ref in request["workbooks"]:
        with workbook(ref, read_blob) as book:
            submission = single(book, "Submission")
            month = submission["period_month"]
            if submission["department"] != department or submission["status"] != "Closed":
                raise WorkbookError(f"{ref['blob']}: expected a closed {department} submission")
            if month in received or month not in required:
                raise WorkbookError(f"{ref['blob']}: duplicate or unexpected month {month}")
            received.add(month)
            if "BusinessNotes" in book:
                notes = records(book, "BusinessNotes", "note_id", "event_date", month, products, seen)
                deque(notes, maxlen=0)  # Validate the optional sheet without retaining its rows.
            yield ref, book, month, products, seen
    if missing := sorted(required - received):
        raise WorkbookError(f"Missing {department} months: {', '.join(missing)}")


def records(book, sheet, id_field, date_field, month, products, seen):
    for row in rows(book, sheet):
        key = row[id_field]
        check_id(seen, sheet, key)
        if row[date_field][:7] != month:
            raise WorkbookError(f"{sheet} {key}: date outside {month}")
        if row["product_id"] is not None and row["product_id"] not in products:
            raise WorkbookError(f"{sheet} {key}: unknown product {row['product_id']}")
        yield row


def reconcile(book, department, totals):
    control = single(book, "ControlTotals", department + "ControlTotals")
    for field, expected in control.items():
        if totals[field] != expected:
            raise WorkbookError(f"ControlTotals {field}: calculated {totals[field]}, declared {expected}")


def money(value):
    """Convert exact arithmetic to a JSON number at the output boundary."""
    number = float(value)
    if Decimal(str(number)) != value:
        raise WorkbookError("Currency total exceeds the lossless JSON number range")
    return number
