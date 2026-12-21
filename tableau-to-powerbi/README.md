# Tableau to Power BI converter (draft)

Reads a Tableau workbook (`.twb` or `.twbx`) and writes a Power BI project (`.pbip`) with the same
sheets, formulas, filters, colors and page positions, filled with made-up data.

It needs Python 3.10 or later and nothing else.

```bash
cd tableau-to-powerbi
python -m t2pbi convert "My Workbook.twbx" --out converted
```

Open `converted/My Workbook/My Workbook.pbip` in Power BI Desktop and refresh once. Then read
`conversion-report.md` in the same folder. It gives every item one result: converted, approximated,
not converted or not used, with the difference or the reason.

| The report lists | Details |
|---|---|
| Sheets, formulas, source fields | Including the ones nothing uses |
| Filters | Data source, sheet, action and shared filters |
| Table calculations, parameters, actions | One line each |
| Dashboard objects | Every sheet, control, text box, image and legend |
| Layout differences | Dashboard by dashboard |

The list is read from the workbook, not from the output, so an item the converter forgot shows up as
"not converted" instead of disappearing.

| Option | Use |
|---|---|
| `--personal "Field"` | Treat a field as personal when its name does not show it. Repeatable |
| `--rows 5000` | Made-up rows per table (default 2,000) |

## Personal data

- Source rows are never opened, including the files packed inside a `.twbx`.
- Names, IDs, birth dates, addresses and similar fields are found **by field name** and get invented
  values. Check the list in the conversion report, and add any that were missed with `--personal`.
- Real values also sit in the workbook file itself, in filters, groups, aliases, parameter lists and
  formulas. Those attached to a personal field are replaced.
- The output is searched for the replaced values before it is saved. If one is found, nothing is saved.
- Titles and dashboard text are copied as written. Read them before sharing.

Never commit real workbooks. `.gitignore` blocks `.twb`, `.twbx` and `converted/`.

## Checking the numbers

"Converted" means translated with no known difference. It is not proof that the numbers match. To prove it:

1. In Tableau, point the workbook's data source at the CSV in `test-data/`. Power BI already uses the
   same rows.
2. Export the same sheet from both: Tableau **Worksheet > Export > Data**, Power BI **More options >
   Export data**.
3. Compare them:

```bash
python -m t2pbi compare tableau.csv powerbi.csv --key "School" --map "Distinct count of ID=Students"
```

The match rate counts a row found on only one side as a miss. Values shown with different rounding
match when they agree to the shorter one.

## What it handles

| Tableau | Power BI |
|---|---|
| Row-level formulas, groups | Calculated columns |
| FIXED expressions | Calculated columns, unaffected by ordinary filters, as in Tableau |
| SUM or AVG of a FIXED expression | Measure that counts each group once, not once per row |
| INCLUDE, EXCLUDE | Measures. EXCLUDE is flagged for review |
| Percent of total, difference, running total, rank, WINDOW, INDEX, LOOKUP | Measures that follow the direction and sort order in the file |
| Parameters | Slicer tables. Measures follow them; calculated columns stay at the current value and are flagged |
| Null logic | Explicit blank checks, because DAX treats blank as 0 |
| Bars, lines, bar-and-line, scatter, text tables, highlight tables | The matching Power BI visual |
| Filters, filter controls and which sheets they affect | Visual filters, slicers and interactions |
| Data source filters | A report-wide filter that FIXED expressions also respect |
| Filters by formula, top and bottom filters | Applied, and flagged for review |
| Sort orders, aliases, category colors, number formats, live titles | Kept |

A sheet is not shown when one of its filters cannot be converted, because its numbers would be wrong.
Two kinds are the exception and are flagged on the sheet: filters on empty values, and filters set by
clicking another sheet.

**Not converted, always reported:** filled and point maps, data blending, sets, numeric bins,
secondary table calculations, subtotals, regular expressions, trend and reference lines drawn by Tableau, images,
phone layouts, fonts, and link or parameter actions. A data source that relates several tables is
flattened into one and flagged.

## Limits to know about

- Text comparisons ignore upper and lower case in Power BI. Tableau usually does not.
- Tableau's `kind='hide'` filter is read as "hidden but still counted in table calculations". That
  reading comes from the file format, not from documentation.
- DAX is not run here. Microsoft's tools check the model structure and report files, but a formula
  error appears only when Power BI Desktop loads the project.

## Tests

```bash
python -m pytest tests
```

The tests use a small invented workbook in `tests/sample.py`.
