"""Account for every item in the workbook: converted, approximated, not converted or not used.

The lists here are read from the workbook, not from the output, so an item the converter
forgot shows up as "not converted" instead of disappearing.
"""
from collections import Counter, OrderedDict

from . import dax
from .dax import Unsupported

OK, NEAR, NO, UNUSED = "converted", "approximated", "not converted", "not used"
STATUS = [OK, NEAR, NO, UNUSED]
FORGOTTEN = (NO, "The converter does not handle this item.")
LOST_SHEET = (NO, "Its worksheet was not converted.")


def formulas(plan):
    """[(caption, status, reason)] for every calculated field and group."""
    out = []
    used = {(i.ds, i.column) for ws in plan.wb.worksheets for i in ws.instances.values()}
    for dsn, table in plan.tables.items():
        for name, f in table.ds.fields.items():
            if not f.formula and not f.group_of:
                continue
            issues = plan.formula_issues.get((dsn, name), [])
            built = name in table.by_field or any(k[0] == name for k in table.measures)
            why = " ".join(dict.fromkeys(i.text for i in issues if i.level == "review"))
            if built:
                status = NEAR if why else OK
            else:
                why = _try(table, name)
                status = NO if why else UNUSED
                if status == UNUSED and (dsn, name) in used:
                    status, why = LOST_SHEET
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


def _worksheets(plan):
    for name, s in plan.sheets.items():
        texts = [i.text for i in s["issues"] if i.level != "info"]
        yield name, "", s["status"], " ".join(texts)


def _source_fields(plan):
    for table in plan.tables.values():
        for name, f in table.ds.fields.items():
            if f.formula or f.group_of:
                continue
            if f.unsupported:
                yield f.caption, table.ds.caption, NO, f"{f.unsupported}."
            else:
                yield f.caption, table.ds.caption, OK if name in table.by_field else UNUSED, ""


def _filters(plan):
    for table in plan.tables.values():
        for f in table.ds.filters:
            yield (table.caption(f.instance), f"data source {table.ds.caption}",
                   *plan.status.get(id(f), FORGOTTEN))
        for f in table.ds.shared:
            missing = [w.name for w in plan.wb.worksheets if table.ds.name in w.datasources
                       and all(x.instance != f.instance for x in w.filters)]
            if missing:
                yield (_field(plan, f, None), f"shared filter of {table.ds.caption}", NEAR,
                       "The file does not list it on these sheets, so it is not applied there: "
                       + ", ".join(missing) + ".")
    for ws in plan.wb.worksheets:
        lost = plan.sheets[ws.name]["visual"] is None
        for f in ws.filters:
            status = LOST_SHEET if lost else plan.status.get(id(f), FORGOTTEN)
            yield _field(plan, f, ws), ws.name, *status


def _field(plan, f, ws):
    """Caption of a filtered field."""
    sheets = [ws] if ws else plan.wb.worksheets
    inst = next((w.instances[(f.ds, f.instance)] for w in sheets
                 if (f.ds, f.instance) in w.instances), None)
    column = inst.column if inst else f.instance
    return plan.tables[f.ds].caption(column) if f.ds in plan.tables else column.strip("[]")


def _table_calcs(plan):
    for ws in plan.wb.worksheets:
        sheet, seen = plan.sheets[ws.name], set()
        for ref in [*ws.rows, *ws.cols, *(r for _, r in ws.encodings), *ws.measure_values]:
            p = ws.instances.get(ref)
            if p is None or ref in seen or p.ds not in plan.tables:
                continue
            table = plan.tables[p.ds]
            try:
                formula = table.model.field_level(p.column) == "tablecalc"
            except Unsupported:
                formula = False
            if not p.calc and not formula:
                continue
            seen.add(ref)
            if p.name in sheet["calcs"]:
                status = sheet["calcs"][p.name]
                if sheet["visual"] is None and status[0] != NO:
                    status = LOST_SHEET
            else:
                status = LOST_SHEET if sheet["visual"] is None else FORGOTTEN
            kind = f" ({p.calc.kind})" if p.calc and p.calc.kind else ""
            yield table.caption(p.column) + kind, ws.name, *status


def _parameters(plan):
    for p in plan.wb.parameters.values():
        why = []
        if p.domain != "list":
            why.append("Offers a list of values instead of free entry.")
        fixed = f"parameter \"{p.caption}\""
        if any(fixed in i.text for issues in plan.formula_issues.values() for i in issues):
            why.append("Some calculated columns stay at its current value.")
        yield p.caption, "", NEAR if why else OK, " ".join(why)


def _objects(plan):
    for board in plan.wb.dashboards:
        for z in board.zones:
            yield plan.zone_name(z), board.name, *plan.status.get(id(z), FORGOTTEN)


def _actions(plan):
    sheets = plan.sheets
    for a in plan.wb.actions:
        where = a.dashboard or a.worksheet or ""
        if a.worksheet in sheets and sheets[a.worksheet]["visual"] is None:
            yield a.name, where, NO, "The sheet it starts from was not converted."
        elif a.kind == "tsl-filter" and a.dashboard:
            yield (a.name, where, NEAR, "Power BI filters by every field of the item clicked. "
                   "Tableau can limit the fields and the sheets.")
        elif a.kind == "brush" and a.dashboard:
            yield (a.name, where, NEAR, "Power BI highlights by every field of the item clicked.")
        elif a.kind == "brush":
            yield (a.name, where, NEAR, "Power BI highlights inside a visual by itself, by the item "
                   "clicked and not by a chosen field.")
        else:
            yield a.name, where, NO, f"No conversion for a \"{a.kind}\" action."


def items(plan):
    """{kind: [(name, where, status, reason)]} for everything in the workbook."""
    return OrderedDict([
        ("Worksheets", list(_worksheets(plan))),
        ("Calculated fields and groups", [(n, "", s, w) for n, s, w in formulas(plan)]),
        ("Source fields", list(_source_fields(plan))),
        ("Filters", list(_filters(plan))),
        ("Table calculations", list(_table_calcs(plan))),
        ("Parameters", list(_parameters(plan))),
        ("Dashboard objects", list(_objects(plan))),
        ("Actions", list(_actions(plan))),
    ])


def summary(plan):
    """{kind: {status: count}}"""
    out = {}
    for kind, rows in items(plan).items():
        found = Counter(r[2] for r in rows)
        out[kind] = {s: found.get(s, 0) for s in STATUS}
    return out


def _cell(text):
    return " ".join(str(text).split()).replace("|", "\\|")


def markdown(plan):
    everything, counts = items(plan), summary(plan)
    total = Counter()
    for row in counts.values():
        total.update(row)
    lines = [f"# Conversion report: {plan.wb.name}", "",
             f"All {sum(total.values())} items in the workbook are listed below, each with one "
             "result.", "",
             "- **Converted:** translated with no known difference. It does not mean the numbers "
             "have been checked against Tableau.",
             "- **Approximated:** the nearest match, with the difference named.",
             "- **Not converted:** missing from the Power BI file, with the reason.",
             "- **Not used:** nothing in the workbook shows it, so it was left out.", "",
             "| Item | Converted | Approximated | Not converted | Not used |", "|---|---|---|---|---|"]
    for kind, row in counts.items():
        lines.append(f"| {kind} | " + " | ".join(str(row[s]) for s in STATUS) + " |")
    lines += ["| **Total** | " + " | ".join(f"**{total[s]}**" for s in STATUS) + " |", "",
              f"Dashboards: {len(plan.wb.dashboards)}, one page each.", "",
              "## Layout differences", ""]
    for board in plan.wb.dashboards:
        if board.containers:
            plan_note = f"{board.containers} layout containers or blank spaces have no equivalent. " \
                        "The objects inside keep their positions."
            lines += _notes(f"Dashboard \"{board.name}\"", [plan_note, *plan.layout[board.name]])
        else:
            lines += _notes(f"Dashboard \"{board.name}\"", plan.layout[board.name])
    boards = {b.name for b in plan.wb.dashboards}
    for name, notes in plan.layout.items():
        if name not in boards:
            lines += _notes(name, notes)
    lines += ["On every page: text uses Power BI's default font, not Tableau's.", ""]
    for kind, rows in everything.items():
        if rows:
            lines += [f"## {kind}", "", "| Name | Where | Result | Difference or reason |",
                      "|---|---|---|---|"]
            lines += [f"| {_cell(n)} | {_cell(where)} | {status.capitalize()} | {_cell(why)} |"
                      for status in (NO, NEAR, OK, UNUSED)
                      for n, where, s, why in rows if s == status] + [""]
    notes = plan.notes + plan.scrub.notes
    if notes:
        lines += ["## Other differences to know about", ""] + [f"- {n}" for n in notes] + [""]
    lines += ["## Data", "", "All rows are made up. No source rows were read.", ""]
    personal = sorted({plan.wb.datasources[d].fields[n].caption for d, n in plan.scrub.kinds})
    if personal:
        lines += ["Fields treated as personal, with invented values: " + ", ".join(personal) + ".", ""]
    for ds in plan.wb.datasources.values():
        kinds = ", ".join(ds.connections) or "unknown"
        lines.append(f"- \"{ds.caption}\" came from: {kinds}. To use live data, replace the Source "
                     "step of this table in Power Query and keep the column names.")
    return "\n".join(lines) + "\n"


def _notes(title, notes):
    return [f"### {title}", ""] + [f"- {_cell(n)}" for n in notes or ["None found."]] + [""]
