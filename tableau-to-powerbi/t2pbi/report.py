"""Account for every item in the workbook: converted, needs review or not converted."""
from collections import Counter

from . import dax
from .dax import Unsupported

STATUS = ["converted", "review", "not converted", "not used"]


def formulas(plan):
    """[(caption, status, reason)] for every calculated field."""
    out = []
    used = {(i.ds, i.column) for ws in plan.wb.worksheets for i in ws.instances.values()}
    for dsn, table in plan.tables.items():
        for name, f in table.ds.fields.items():
            if not f.formula and not f.group_of:
                continue
            issues = plan.formula_issues.get((dsn, name), [])
            built = name in table.by_field or any(k[0] == name for k in table.measures)
            why = "; ".join(dict.fromkeys(i.text for i in issues if i.level == "review"))
            if not built:
                why = _try(table, name)
                status = "not converted" if why else "not used"
                if status == "not used" and (dsn, name) in used:
                    status, why = "not converted", "its worksheet was not converted"
            else:
                status = "review" if why else "converted"
            out.append((f.caption, status, why))
    return out


def _try(table, name):
    """Reason a formula cannot be translated, or an empty string."""
    model = table.model
    try:
        f = model.field(name)
        level = model.field_level(name)
        tr = dax.Translator(model, "column" if level == "row" else "measure",
                            [("[any]", None)] if level == "tablecalc" else None)
        tr.group(f) if f.group_of else tr.top(model.ast[name])
    except Unsupported as e:
        return str(e)
    return ""


def summary(plan):
    calc = Counter(s for _, s, _ in formulas(plan))
    sheets = Counter(s["status"] for s in plan.sheets.values())
    return {"sheets": {k: sheets.get(k, 0) for k in STATUS},
            "formulas": {k: calc.get(k, 0) for k in STATUS}}


def markdown(plan):
    counts = summary(plan)
    lines = [f"# Conversion report: {plan.wb.name}", "",
             "\"Converted\" means translated with nothing flagged. It does not mean the numbers "
             "have been checked against Tableau.", "",
             "| Item | Converted | Needs review | Not converted | Not used |",
             "|---|---|---|---|---|"]
    for label, key in (("Worksheets", "sheets"), ("Calculated fields and groups", "formulas")):
        lines.append(f"| {label} | " + " | ".join(str(counts[key][s]) for s in STATUS) + " |")
    lines += ["", f"Dashboards: {len(plan.wb.dashboards)}. Parameters: {len(plan.wb.parameters)}.", ""]
    for status, title in (("not converted", "Not converted"), ("review", "Needs review")):
        rows = [(n, s) for n, s in plan.sheets.items() if s["status"] == status]
        calcs = [r for r in formulas(plan) if r[1] == status]
        if rows or calcs:
            lines += [f"## {title}", ""]
            for name, s in rows:
                texts = [i.text for i in s["issues"] if i.level != "info"]
                lines.append(f"- Worksheet \"{name}\": {' '.join(texts)}")
            lines += [f"- Formula \"{n}\": {why}" for n, _, why in calcs] + [""]
    notes = plan.notes + plan.scrub.notes
    if notes:
        lines += ["## Differences to know about", ""] + [f"- {n}" for n in notes] + [""]
    lines += ["## Data", "", "All rows are made up. No source rows were read.", ""]
    personal = sorted({plan.wb.datasources[d].fields[n].caption for d, n in plan.scrub.kinds})
    if personal:
        lines += ["Fields treated as personal, with invented values: " + ", ".join(personal) + ".", ""]
    for ds in plan.wb.datasources.values():
        kinds = ", ".join(ds.connections) or "unknown"
        lines.append(f"- \"{ds.caption}\" came from: {kinds}. To use live data, replace the Source "
                     "step of this table in Power Query and keep the column names.")
    return "\n".join(lines) + "\n"
