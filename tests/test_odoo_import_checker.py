import contextlib
import csv
import io
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import odoo_import_checker as checker

ROOT = Path(__file__).resolve().parent.parent
HEADER = "Ref;Name;EAN;Cost;Price"
MAPPING = {
    "columns": {
        "Ref": "default_code",
        "Name": "name",
        "EAN": "barcode",
        "Cost": "standard_price",
        "Price": "list_price",
    },
    "required": ["default_code", "name", "list_price"],
    "decimal_mark": ",",
}


class NumberTest(unittest.TestCase):
    def test_reads_decimal_commas(self):
        cases = {
            "12,5": "12.5",
            "1.234,56 €": "1234.56",
            "€ 1.234.567": "1234567",
            "1 234,50": "1234.50",
            "-1 234 567 €": "-1234567",
            "£12": "12",
            "0": "0",
            "-3,20": "-3.20",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(checker.parse_number(text, ","), Decimal(expected))

    def test_reads_decimal_points(self):
        self.assertEqual(checker.parse_number("1,234.56", "."), Decimal("1234.56"))

    def test_does_not_guess_the_other_format(self):
        for text in ("12.50", "0.125", "1,234.56", "12,5,0", "ask", "€"):
            with self.subTest(text=text):
                self.assertIsNone(checker.parse_number(text, ","))

    def test_does_not_join_two_numbers(self):
        for text in ("1 2", "12 50", "1€2", "1 234.567", "1.234 567", "12 €/kg"):
            with self.subTest(text=text):
                self.assertIsNone(checker.parse_number(text, ","))


class BarcodeTest(unittest.TestCase):
    def test_accepts_ean_and_upc_codes(self):
        for barcode in ("4006381333931", "73513537", "036000291452"):
            with self.subTest(barcode=barcode):
                self.assertIsNone(checker.barcode_problem(barcode))

    def test_detects_a_wrong_digit(self):
        self.assertIn("check digit", checker.barcode_problem("4006381333932"))

    def test_detects_a_wrong_length_or_letters(self):
        for barcode in ("12345", "40063813339310", "ABC6381333931"):
            with self.subTest(barcode=barcode):
                self.assertIsNotNone(checker.barcode_problem(barcode))

    def test_detects_codes_that_excel_saved_as_numbers(self):
        for barcode in ("4,00638E+12", "4.00638E+12", "4E+12"):
            with self.subTest(barcode=barcode):
                self.assertIn("Excel", checker.barcode_problem(barcode))


class FileTest(unittest.TestCase):
    """Run the whole script on small files."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_checker(self, rows, header=HEADER, encoding="utf-8", mapping=MAPPING):
        (self.folder / "mapping.json").write_text(json.dumps(mapping), encoding="utf-8")
        text = "\n".join([header, *rows]) + "\n"
        (self.folder / "list.csv").write_bytes(text.encode(encoding))
        with contextlib.redirect_stdout(io.StringIO()):
            with contextlib.redirect_stderr(io.StringIO()) as self.stderr:
                return checker.main(
                    [str(self.folder / "list.csv"), "--mapping", str(self.folder / "mapping.json")]
                )

    def clean_rows(self):
        with (self.folder / "list_clean.csv").open(encoding="utf-8", newline="") as file:
            return list(csv.DictReader(file))

    def report_rows(self):
        with (self.folder / "list_report.csv").open(encoding="utf-8-sig", newline="") as file:
            return list(csv.DictReader(file, delimiter=";"))

    def test_a_correct_file_is_ready_to_import(self):
        code = self.run_checker(["A1;  Blue   paint ;4006381333931;1.200,00 €;1.500,50 €"])
        self.assertEqual(code, 0)
        self.assertEqual(self.report_rows(), [])
        self.assertEqual(
            self.clean_rows(),
            [
                {
                    "default_code": "A1",
                    "name": "Blue paint",
                    "barcode": "4006381333931",
                    "standard_price": "1200.00",
                    "list_price": "1500.50",
                }
            ],
        )

    def test_reads_windows_1252_files(self):
        self.assertEqual(self.run_checker(["A1;Cinta métrica;;1;2"], encoding="cp1252"), 0)
        self.assertEqual(self.clean_rows()[0]["name"], "Cinta métrica")

    def test_reads_utf_16_files(self):
        self.assertEqual(self.run_checker(["A1;Cinta métrica;;1;2"], encoding="utf-16"), 0)
        self.assertEqual(self.clean_rows()[0]["name"], "Cinta métrica")

    def test_an_unknown_encoding_stops_the_check(self):
        self.assertEqual(self.run_checker(["A1;Caf\x81;;1;2"], encoding="latin-1"), 2)
        self.assertIn("is not plain text", self.stderr.getvalue())
        self.assertFalse((self.folder / "list_clean.csv").exists())

    def test_reads_commas_and_quotes(self):
        code = self.run_checker(
            ['A1,"Screws, box of 100",,"1,10","2,20"'], header="Ref,Name,EAN,Cost,Price"
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.clean_rows()[0]["name"], "Screws, box of 100")
        self.assertEqual(self.clean_rows()[0]["list_price"], "2.20")

    def test_required_values_cannot_be_empty(self):
        self.assertEqual(self.run_checker(["A1;;;1;2", "A2;Paint;;1;"]), 1)
        self.assertEqual(self.clean_rows(), [])
        self.assertEqual([row["field"] for row in self.report_rows()], ["name", "list_price"])

    def test_no_repeated_row_is_kept(self):
        self.run_checker(["A1;Paint;;1;2", "B2;Brush;;1;2", "a1;Other paint;;1;3"])
        self.assertEqual([row["default_code"] for row in self.clean_rows()], ["B2"])
        self.assertEqual([row["row"] for row in self.report_rows()], ["2", "4"])

    def test_a_price_below_the_cost_is_only_a_warning(self):
        self.assertEqual(self.run_checker(["A1;Paint;;10;9,5"]), 0)
        self.assertEqual(len(self.clean_rows()), 1)
        self.assertEqual(self.report_rows()[0]["level"], "warning")

    def test_negative_prices_are_errors(self):
        self.assertEqual(self.run_checker(["A1;Paint;;1;-2"]), 1)

    def test_a_row_with_a_loose_separator_is_an_error(self):
        self.run_checker(["A1;Paint; red;;1;2", "B2;Brush;;1;2"])
        self.assertEqual([row["default_code"] for row in self.clean_rows()], ["B2"])
        self.assertIn("6 columns instead of 5", self.report_rows()[0]["message"])

    def test_blank_rows_do_not_change_the_row_numbers(self):
        self.run_checker(["", ";;;;", "A1;;;1;2"])
        self.assertEqual(self.report_rows()[0]["row"], "4")

    def test_a_missing_column_stops_the_check(self):
        self.assertEqual(self.run_checker(["A1;Paint;1;2"], header="Ref;Name;Cost;Price"), 2)
        self.assertIn('the column "EAN" is not in the file', self.stderr.getvalue())
        self.assertFalse((self.folder / "list_clean.csv").exists())

    def test_a_quotation_mark_out_of_place_stops_the_check(self):
        self.assertEqual(self.run_checker(['A1;"Paint;;1;2', 'B2;"Brush;;1;2']), 2)
        self.assertIn("line 3 has a quotation mark out of place", self.stderr.getvalue())

    def test_inches_in_a_name_are_not_a_problem(self):
        self.assertEqual(self.run_checker(['A1;Pipe 1/2" steel;;1;2']), 0)
        self.assertEqual(self.clean_rows()[0]["name"], 'Pipe 1/2" steel')

    def test_a_wrong_mapping_stops_the_check(self):
        mapping = dict(MAPPING, required=["categ_id"])
        self.assertEqual(self.run_checker(["A1;Paint;;1;2"], mapping=mapping), 2)
        self.assertIn('"categ_id" is required', self.stderr.getvalue())

    def test_a_mapping_with_the_wrong_types_stops_the_check(self):
        changes = [{"columns": {"Ref": ["default_code"]}}, {"columns": {}}, {"required": "name"}]
        for change in changes:
            with self.subTest(change=change):
                mapping = {**MAPPING, **change}
                self.assertEqual(self.run_checker(["A1;Paint;;1;2"], mapping=mapping), 2)
                self.assertIn("has to", self.stderr.getvalue())

    def test_the_report_does_not_carry_formulas(self):
        self.run_checker(["=1+1;Paint;;1;2", "=1+1;Brush;;1;-3,20"])
        values = [row["value"] for row in self.report_rows()]
        self.assertEqual(sorted(values), ["'=1+1", "'=1+1", "-3,20"])

    def test_the_report_guards_plus_codes_pipes_and_split_cells(self):
        for reference in ("+00123", "|calc", "Paint;=CMD|calc"):
            with self.subTest(reference=reference):
                self.run_checker([f'"{reference}";Paint;;1;2', f'"{reference}";Brush;;1;3'])
                values = [row["value"] for row in self.report_rows()]
                self.assertEqual(values, ["'" + reference] * 2)

    def test_the_clean_file_keeps_values_that_look_like_formulas(self):
        products = [
            ("+00123", "Charger 220V, +5V"),
            ("-A9", "|calc"),
            ("=1+1", "@SUM(1,2)"),
            ("B2", "Paint;=CMD|calc"),
        ]
        code = self.run_checker([f'{reference};"{name}";;1;2' for reference, name in products])
        self.assertEqual(code, 0)
        kept = [(row["default_code"], row["name"]) for row in self.clean_rows()]
        self.assertEqual(kept, products)

    def test_corrupted_excel_barcodes_are_not_reported_as_duplicates_of_each_other(self):
        code = self.run_checker(["A1;Paint;2,00000E+12;1;2", "B2;Brush;2,00000E+12;1;3"])
        self.assertEqual(code, 1)
        messages = [row["message"] for row in self.report_rows()]
        self.assertEqual(len(messages), 2)
        for msg in messages:
            self.assertIn("Excel", msg)
            self.assertNotIn("repeated", msg)

    def test_an_xlsx_binary_file_gets_a_clear_message(self):
        (self.folder / "mapping.json").write_text(json.dumps(MAPPING), encoding="utf-8")
        (self.folder / "list.xlsx").write_bytes(b"PK\x03\x04fake-xlsx-content")
        with contextlib.redirect_stdout(io.StringIO()):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code = checker.main(
                    [str(self.folder / "list.xlsx"), "--mapping", str(self.folder / "mapping.json")]
                )
        self.assertEqual(code, 2)
        self.assertIn("Excel workbook", err.getvalue())

    def test_nothing_is_overwritten_if_the_clean_file_cannot_be_written(self):
        (self.folder / "list_clean.csv").mkdir()
        self.assertEqual(self.run_checker(["A1;Paint;;1;2"]), 2)
        self.assertFalse((self.folder / "list_report.csv").exists())

    def test_rejects_formula_in_mapping_field_names(self):
        bad = {**MAPPING, "columns": {**MAPPING["columns"], "EAN": "=CMD|calc"}}
        self.assertEqual(self.run_checker(["A1;Paint;;1;2"], mapping=bad), 2)
        self.assertIn("not a valid Odoo field name", self.stderr.getvalue())

    def test_nothing_is_written_if_the_report_cannot_be(self):
        (self.folder / "list_report.csv").mkdir()
        self.assertEqual(self.run_checker(["A1;Paint;;1;2"]), 2)
        self.assertFalse((self.folder / "list_clean.csv").exists())


class ExampleTest(unittest.TestCase):
    def test_the_example_gives_the_files_shown_in_the_readme(self):
        examples = ROOT / "examples"
        with tempfile.TemporaryDirectory() as folder:
            with contextlib.redirect_stdout(io.StringIO()):
                code = checker.main(
                    [
                        str(examples / "supplier_price_list.csv"),
                        "--mapping",
                        str(examples / "mapping.json"),
                        "--output-dir",
                        folder,
                    ]
                )
            self.assertEqual(code, 1)
            for name in ("supplier_price_list_clean.csv", "supplier_price_list_report.csv"):
                with self.subTest(name=name):
                    self.assertEqual(
                        (Path(folder) / name).read_text(encoding="utf-8"),
                        (examples / name).read_text(encoding="utf-8"),
                    )


if __name__ == "__main__":
    unittest.main()
