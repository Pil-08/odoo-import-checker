# odoo-import-checker

Checks a supplier's product list before it is imported into Odoo.

Product lists from suppliers are rarely ready to import. A reference appears twice, a price uses the wrong decimal mark, or Excel has turned a barcode into `2,00000E+12`. This script finds those rows before they reach the product database.

It takes the supplier's CSV and writes two files:

- a **clean CSV**, with Odoo's field names as headers and only the rows that are ready to import;
- a **report** with the rows somebody has to look at: which row, which field, which value and what is wrong with it.

It is a single Python file that uses only the standard library. It doesn't connect to Odoo: the clean file is uploaded from Odoo's own import screen, which matches the columns by their field names.

## Try it

Tested with Python 3.12.

```
git clone https://github.com/Pil-08/odoo-import-checker.git
cd odoo-import-checker
python odoo_import_checker.py examples/supplier_price_list.csv --mapping examples/mapping.json
```

```
Rows read:       14
Ready to import: 7  -> supplier_price_list_clean.csv
With errors:     7  -> supplier_price_list_report.csv
Warnings:        1
```

The report for that example, with invented products and barcodes:

| row | level | field | value | message |
|---|---|---|---|---|
| 5 | error | list_price | 3.95 € | is not a number written with decimal commas |
| 6 | error | default_code | LLA-0220 | is repeated in row 11 |
| 8 | error | barcode | 2,00000E+12 | has lost digits: Excel saved it as a number |
| 10 | error | barcode | 2000000000094 | has a wrong digit: the check digit does not match |
| 11 | error | default_code | LLA-0220 | is repeated in row 6 |
| 12 | error | name | | is missing |
| 13 | warning | list_price | 2,95 € | is below the cost (3,40 €) |
| 14 | error | (whole row) | ABR-0001 | has 7 columns instead of 6 |

The files are in [`examples/`](examples/).

## What it checks

| Problem | Level |
|---|---|
| A required field is empty | Error |
| A reference or a barcode is repeated | Error in every row that shares it |
| A price or a weight can't be read, or is negative | Error |
| A barcode is not an EAN or UPC code, or its check digit doesn't match | Error |
| Excel saved the barcode as a number and lost digits | Error |
| A row has more or fewer columns than the header | Error |
| The sale price is zero or below the cost | Warning |

Rows with errors are left out of the clean file. Rows with warnings stay in it.

Two decisions behind that table:

- **Repeated rows are all left out**, including the first one. The script can't know which of the two prices is the right one, so a person decides. Rows with the wrong number of columns are reported, but not compared with the others.
- **Numbers are not guessed.** In a list with decimal commas, `12.50` could be 12.50 or a mistyped 1250, so it goes to the report.

## Another supplier, another mapping

Each supplier names its columns in its own way. A small JSON file says what each one is in Odoo:

```json
{
  "columns": {
    "Referencia": "default_code",
    "Descripción": "name",
    "EAN": "barcode",
    "Coste": "standard_price",
    "PVP": "list_price",
    "Peso (kg)": "weight"
  },
  "required": ["default_code", "name", "list_price"],
  "decimal_mark": ","
}
```

Any other Odoo field can be added to `columns`. Its values are copied as text, with the extra spaces removed. The separator (semicolon, comma or tab) and the encoding (UTF-8, UTF-16 or Windows-1252) are detected.

A reference such as `+00123` is copied as it is too. Only the report, which is meant for Excel, puts an apostrophe in front of a value that looks like a formula. The clean file has no such guard, so import it straight into Odoo instead of opening it in Excel first.

The exit code is `0` when there are no errors, `1` when some rows have them and `2` when the file or the mapping can't be used, or the results can't be written.

## What it doesn't do

It looks at the list on its own and doesn't know which products are already in Odoo. To update a product, Odoo needs a column with its [External ID](https://www.odoo.com/documentation/18.0/applications/essentials/export_import_data.html), and suppliers don't send one. For a first import that is not a problem; for a list of new prices, first add the External ID from an Odoo export, in a column mapped to `id`.

## Tests

```
python -m unittest
```

## License

[MIT](LICENSE). This project is not affiliated with Odoo S.A.
