"""Check a supplier's product list before importing it into Odoo.

The supplier's CSV goes in and two files come out:

* a clean CSV, with Odoo's field names as headers and only the rows that are
  ready to import;
* a report with the rows somebody has to look at: which row, which field, which
  value and what is wrong with it.

It uses only the Python standard library and never connects to Odoo.
"""

from __future__ import annotations

import argparse
import codecs
import csv
import io
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ERROR = "error"  # the row is left out of the clean file
WARNING = "warning"  # the row is kept, but somebody should look at it

NUMBER_FIELDS = ("standard_price", "list_price", "weight")
UNIQUE_FIELDS = ("default_code", "barcode")
BARCODE_LENGTHS = (8, 12, 13, 14)  # EAN-8, UPC-A, EAN-13 and GTIN-14


class InputError(Exception):
    """The file or the mapping cannot be used, so there is nothing to check."""


@dataclass(frozen=True)
class Mapping:
    """How a supplier writes its file and what each column is in Odoo."""

    columns: dict[str, str]  # supplier's column -> Odoo field
    required: list[str]  # Odoo fields that cannot be empty
    decimal_mark: str  # "," or "."


@dataclass(frozen=True)
class Issue:
    row: int  # row number, as Excel shows it
    level: str
    field: str
    value: str
    message: str


# --- Reading -----------------------------------------------------------------


def load_mapping(path: Path) -> Mapping:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        columns = data["columns"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InputError(f"the mapping {path} cannot be read ({error!r})") from error

    required = data.get("required", ["default_code", "name"])
    decimal_mark = data.get("decimal_mark", ",")
    if not columns or not isinstance(columns, dict) or not is_text(columns.values()):
        raise InputError('"columns" has to say which Odoo field each column is')
    if not isinstance(required, list) or not is_text(required):
        raise InputError('"required" has to be a list of Odoo fields')
    if decimal_mark not in (",", "."):
        raise InputError('"decimal_mark" has to be "," or "."')
    columns = {column: tidy(field) for column, field in columns.items()}
    fields = list(columns.values())
    for field in fields:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_./]*", field):
            raise InputError(f'"{field}" is not a valid Odoo field name')
    if len(set(fields)) != len(fields):
        raise InputError("the mapping sends two columns to the same Odoo field")
    for field in required:
        if field not in fields:
            raise InputError(f'"{field}" is required, but no column is mapped to it')
    return Mapping(columns, required, decimal_mark)


def is_text(values: Iterable[object]) -> bool:
    return all(isinstance(value, str) for value in values)


def decode(data: bytes) -> str:
    """Read the encodings Excel saves in: UTF-8, UTF-16 and Windows-1252."""
    if data.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
        raise InputError("the file is an Excel workbook (.xlsx or .xls); save it as CSV first")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ["utf-16"]
    else:
        if b"\x00" in data:
            raise InputError("the file is binary, not plain text in UTF-8, UTF-16 or Windows-1252")
        encodings = ["utf-8-sig", "cp1252"]
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise InputError("the file is not plain text in UTF-8, UTF-16 or Windows-1252")


def tidy(text: str) -> str:
    """Remove the spaces at both ends and the repeated ones in between."""
    return " ".join(text.split())


def read_table(text: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """Return the header and the rows, each one with its row number."""
    first_line = text.split("\n", 1)[0]
    delimiter = max(";,\t", key=first_line.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    rows = []
    try:
        for number, cells in enumerate(reader, start=1):
            cells = [tidy(cell) for cell in cells]
            if any(cells):
                rows.append((number, cells))
    except csv.Error as error:
        # Reading on would join two products in one row without saying so.
        detail = str(error).lower()
        if '"' in detail or "quote" in detail or "unexpected end of data" in detail or "new-line" in detail:
            raise InputError(f"line {reader.line_num} has a quotation mark out of place") from error
        raise InputError(f"line {reader.line_num} cannot be read as CSV ({error})") from error
    if not rows:
        raise InputError("the file is empty")
    header = rows[0][1]
    return header, rows[1:]


def locate_columns(header: list[str], mapping: Mapping) -> dict[str, int]:
    """Return the position in the file of each Odoo field."""
    names = [name.casefold() for name in header]
    positions = {}
    for column, field in mapping.columns.items():
        name = tidy(column).casefold()
        if names.count(name) != 1:
            problem = "appears twice" if name in names else "is not in the file"
            raise InputError(
                f'the column "{column}" {problem}; the file has: {", ".join(header)}'
            )
        positions[field] = names.index(name)
    return positions


# --- Checking ----------------------------------------------------------------


def parse_number(text: str, decimal_mark: str) -> Decimal | None:
    """Read a price such as "1.234,56 €", or return None if it is not clear.

    A number written with the other decimal mark is not guessed. In a file with
    decimal commas, "12.50" could be 12.50 or a mistyped 1250.
    """
    number = re.sub(r"^[€$£] ?| ?[€$£]$", "", text)
    thousands_mark = "." if decimal_mark == "," else ","
    if re.match(r"-?[0-9]+ ", number):
        thousands_mark = " "  # "1 234,56", as it is written in France
    thousands, decimals = re.escape(thousands_mark), re.escape(decimal_mark)
    pattern = rf"-?([1-9][0-9]{{0,2}}({thousands}[0-9]{{3}})+|[0-9]+)({decimals}[0-9]+)?"
    if not re.fullmatch(pattern, number):
        return None
    return Decimal(number.replace(thousands_mark, "").replace(decimal_mark, "."))


def has_valid_check_digit(barcode: str) -> bool:
    """Apply the check that EAN and UPC codes carry in their last digit."""
    *digits, check_digit = [int(character) for character in barcode]
    total = 0
    for position, digit in enumerate(reversed(digits)):
        total += digit * 3 if position % 2 == 0 else digit
    return (total + check_digit) % 10 == 0


def barcode_problem(barcode: str) -> str | None:
    if re.fullmatch(r"[0-9]+([.,][0-9]+)?E\+?[0-9]+", barcode, re.IGNORECASE):
        return "has lost digits: Excel saved it as a number"
    if not re.fullmatch(r"[0-9]+", barcode) or len(barcode) not in BARCODE_LENGTHS:
        return "is not an EAN or UPC code (8, 12, 13 or 14 digits)"
    if not has_valid_check_digit(barcode):
        return "has a wrong digit: the check digit does not match"
    return None


def check_row(
    number: int, values: dict[str, str], mapping: Mapping
) -> tuple[dict[str, str], list[Issue]]:
    """Return the row as Odoo needs it and the list of problems it has."""
    clean = dict(values)
    issues = []

    def report(level: str, field: str, message: str) -> None:
        issues.append(Issue(number, level, field, values[field], message))

    for field in mapping.required:
        if not values[field]:
            report(ERROR, field, "is missing")

    amounts = {}
    for field in NUMBER_FIELDS:
        if not values.get(field):
            continue
        amount = parse_number(values[field], mapping.decimal_mark)
        if amount is None:
            mark = "commas" if mapping.decimal_mark == "," else "points"
            report(ERROR, field, f"is not a number written with decimal {mark}")
        elif amount < 0:
            report(ERROR, field, "is negative")
        else:
            amounts[field] = amount
            clean[field] = format(amount, "f")

    if amounts.get("list_price") == 0:
        report(WARNING, "list_price", "is zero")
    elif "standard_price" in amounts and "list_price" in amounts:
        if amounts["list_price"] < amounts["standard_price"]:
            report(WARNING, "list_price", f"is below the cost ({values['standard_price']})")

    if values.get("barcode"):
        clean["barcode"] = re.sub(r"[\s-]", "", values["barcode"])
        problem = barcode_problem(clean["barcode"])
        if problem:
            report(ERROR, "barcode", problem)

    return clean, issues


def find_repeated(rows: dict[int, dict[str, str]]) -> list[Issue]:
    """Report every row that shares its reference or its barcode with another.

    None of them is kept: only a person can tell which one is right.
    """
    issues = []
    for field in UNIQUE_FIELDS:
        rows_by_value = defaultdict(list)
        for number, values in rows.items():
            value = values.get(field, "")
            if not value:
                continue
            if field == "barcode" and barcode_problem(value) is not None:
                continue
            rows_by_value[value.casefold()].append(number)
        for numbers in rows_by_value.values():
            if len(numbers) == 1:
                continue
            for number in numbers:
                others = ", ".join(str(other) for other in numbers if other != number)
                message = f"is repeated in row {others}"
                issues.append(Issue(number, ERROR, field, rows[number][field], message))
    return issues


def check_table(
    header: list[str], body: list[tuple[int, list[str]]], mapping: Mapping
) -> tuple[list[dict[str, str]], list[Issue]]:
    """Return the rows that are ready to import and all the problems found."""
    positions = locate_columns(header, mapping)
    rows = {}
    issues = []
    for number, cells in body:
        if len(cells) != len(header):
            message = f"has {len(cells)} columns instead of {len(header)}"
            issues.append(Issue(number, ERROR, "(whole row)", cells[0], message))
            continue
        values = {field: cells[position] for field, position in positions.items()}
        rows[number], found = check_row(number, values, mapping)
        issues.extend(found)
    issues.extend(find_repeated(rows))

    with_errors = {issue.row for issue in issues if issue.level == ERROR}
    ready = [values for number, values in rows.items() if number not in with_errors]
    return ready, sorted(issues, key=lambda issue: issue.row)


# --- Writing -----------------------------------------------------------------


def write_clean(path: Path, fields: list[str], rows: list[dict[str, str]]) -> None:
    # No without_formulas() here: Odoo would import the apostrophe as part of
    # the reference or the name.
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def without_formulas(value: str) -> str:
    """Stop Excel from running a supplier's value that looks like a formula."""
    stripped = value.lstrip()
    is_negative_number = bool(re.fullmatch(r"-[0-9][0-9., €$£]*", stripped))
    starts_like_formula = stripped.startswith(("=", "+", "-", "@", "|")) and not is_negative_number
    # Guard against regional delimiter mismatch (e.g. ";" inside a "," CSV opened in European Excel)
    embeds_delimited_formula = bool(re.search(r"[;,]\s*[=+@|]", value))
    return "'" + value if (starts_like_formula or embeds_delimited_formula) else value


def write_report(path: Path, issues: list[Issue]) -> None:
    # Semicolons and a byte order mark: it is what Excel expects in most of
    # Europe to open a CSV in columns and with the accents right.
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["row", "level", "field", "value", "message"])
        for issue in issues:
            value = without_formulas(issue.value)
            writer.writerow([issue.row, issue.level, issue.field, value, issue.message])


# --- Command line ------------------------------------------------------------


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a supplier's product list before importing it into Odoo."
    )
    parser.add_argument("file", type=Path, help="the supplier's CSV file")
    parser.add_argument("--mapping", type=Path, required=True, help="JSON file with the columns")
    parser.add_argument("--output-dir", type=Path, help="default: the folder of the CSV file")
    options = parser.parse_args(arguments)

    output_dir = options.output_dir or options.file.parent
    clean_path = output_dir / f"{options.file.stem}_clean.csv"
    report_path = output_dir / f"{options.file.stem}_report.csv"
    try:
        mapping = load_mapping(options.mapping)
        header, body = read_table(decode(options.file.read_bytes()))
        ready, issues = check_table(header, body, mapping)
        output_dir.mkdir(parents=True, exist_ok=True)
        if report_path.is_dir() or clean_path.is_dir():
            raise InputError("an output path points to a folder instead of a CSV file")
        # Stage to temporary siblings first so neither file is half-updated if one is locked in Excel.
        report_tmp = report_path.with_suffix(".csv.tmp")
        clean_tmp = clean_path.with_suffix(".csv.tmp")
        try:
            write_report(report_tmp, issues)
            write_clean(clean_tmp, list(mapping.columns.values()), ready)
            report_tmp.replace(report_path)
            clean_tmp.replace(clean_path)
        finally:
            for tmp in (report_tmp, clean_tmp):
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
    except (InputError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    with_errors = len({issue.row for issue in issues if issue.level == ERROR})
    warnings = sum(issue.level == WARNING for issue in issues)
    print(f"Rows read:       {len(body)}")
    print(f"Ready to import: {len(ready)}  -> {clean_path.name}")
    print(f"With errors:     {with_errors}  -> {report_path.name}")
    print(f"Warnings:        {warnings}")
    return 1 if with_errors else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # for file names the console cannot show
    sys.exit(main())
