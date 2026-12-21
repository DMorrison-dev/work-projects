"""Turn a parsed Tableau workbook into a plain description of a Power BI project.

The result is ordinary dicts and lists: tables with columns, measures and rows,
and pages with positioned visuals. The writer knows nothing about Tableau.
"""
import re
from collections import OrderedDict
from datetime import date, timedelta

from . import dax, privacy, reader, synth
from . import formula as F
from .dax import Issue, Unsupported

AGG_NAMES = {"Sum": "SUM", "Avg": "AVG", "Min": "MIN", "Max": "MAX", "Count": "COUNT",
             "CountD": "COUNTD", "Median": "MEDIAN", "Stdev": "STDEV", "StdevP": "STDEVP",
             "Var": "VAR", "VarP": "VARP", "Attribute": "ATTR"}
AGG_LABELS = {"CountD": "Distinct count", "Avg": "Average", "Attribute": "Value"}
CALC_LABELS = {"PctTotal": "% of total", "Difference": "Change in", "PctDiff": "% change in",
               "CumTotal": "Running total of", "Rank": "Rank of"}
# derivation: (label suffix, label DAX, sort DAX, label type)
DATE_PARTS = {
    "Year": ("Year", "YEAR({0})", None, "integer"),
    "Quarter": ("Quarter", '"Q" & QUARTER({0})', "QUARTER({0})", "string"),
    "Month": ("Month", 'FORMAT({0}, "mmmm")', "MONTH({0})", "string"),
    "Week": ("Week", "WEEKNUM({0}, 1)", None, "integer"),
    "Weekday": ("Weekday", 'FORMAT({0}, "dddd")', "WEEKDAY({0}, 1)", "string"),
    "Day": ("Day", "DAY({0})", None, "integer"),
    "MY": ("Month and year", 'FORMAT({0}, "mmmm yyyy")', "YEAR({0}) * 100 + MONTH({0})", "string"),
    "MDY": ("Date", "DATE(YEAR({0}), MONTH({0}), DAY({0}))", None, "date"),
    "Day-Trunc": ("Date", "DATE(YEAR({0}), MONTH({0}), DAY({0}))", None, "date"),
    "Month-Trunc": ("Month start", "DATE(YEAR({0}), MONTH({0}), 1)", None, "date"),
    "Quarter-Trunc": ("Quarter start", "DATE(YEAR({0}), 3 * QUARTER({0}) - 2, 1)", None, "date"),
    "Year-Trunc": ("Year start", "DATE(YEAR({0}), 1, 1)", None, "date"),
    "Week-Trunc": ("Week start", "DATE(YEAR({0}), MONTH({0}), DAY({0})) - WEEKDAY({0}, 1) + 1",
                   None, "date"),
}
MAP_MARKS = {"Multipolygon", "Polygon"}
OK, NEAR, NO = "converted", "approximated", "not converted"
MNAMES, MVALUES = "[:Measure Names]", "[Multiple Values]"


def number_format(text, dtype=None):
    """A Tableau number format as a Power BI format string."""
    if text:
        code, body = text[0], text[1:].split(";")[0]
        if code == "p":
            return body
        if code == "n":
            return body
        if code == "*":
            return body or None
    if dtype == "integer":
        return "#,0"
    if dtype == "real":
        return "#,0.00"
    if dtype in ("date", "datetime"):
        return "m/d/yyyy"
    return None


def raw(text, dtype):
    """A Tableau literal as a plain value."""
    text = text or ""
    if dtype == "string":
        return reader.unquote(text)
    if dtype == "boolean":
        return text.lower() == "true"
    if dtype == "integer":
        return int(float(text or 0))
    if dtype == "real":
        return float(text or 0)
    return text.strip("#").replace(" ", "T")


class Names:
    """Hand out names that are unique without regard to case."""

    def __init__(self):
        self.taken = set()

    def get(self, wanted):
        wanted = re.sub(r"\s+", " ", wanted).strip() or "Unnamed"
        name, n = wanted, 2
        while name.lower() in self.taken:
            name, n = f"{wanted} ({n})", n + 1
        self.taken.add(name.lower())
        return name


class Table:
    """One Tableau data source as one flat Power BI table."""

    def __init__(self, ds, name, plan):
        self.ds, self.name, self.plan = ds, name, plan
        self.names = Names()
        self.columns = OrderedDict()        # DAX name -> description
        self.by_field, self.shown, self.measures = {}, {}, {}
        self.model = dax.Model(name, ds.fields, plan.wb.parameters, self.column,
                               lambda p: plan.params[p]["measure"])
        self.used = [set()]                 # row-level fields read, innermost build last
        self.needs = {}                     # field -> row-level fields its column reads
        self.param_filters = []             # data source filters that follow a parameter
        self.lost_filters = []              # captions of data source filters that failed
        self._source_filters()

    def _source_filters(self):
        """Data source filters remove rows before every calculation, FIXED ones included."""
        tests, tr = [], dax.Translator(self.model, "column")
        for f in self.ds.filters:
            status, why = OK, ""
            try:
                if not (f.everything or is_all(f)):
                    if self.filter_uses_param(f, f.instance):
                        self.param_filters.append((f, f.instance))
                        status, why = NEAR, "Follows its parameter, except inside FIXED formulas."
                    else:
                        tests.append(filter_test(tr, f, f.instance))
            except Unsupported as e:
                status, why = NO, f"{e}."
                self.lost_filters.append(self.caption(f.instance))
            self.plan.record(f, status, why)
        if tests:
            self.model.kept = self.add("Kept by data source filters", "boolean", " && ".join(tests),
                                       hidden=True)

    def filter_uses_param(self, f, column):
        tree = self.model.resolve(f.tree) if f.tree else ("field", column)
        return self.model.uses_param(tree)

    def caption(self, column):
        f = self.ds.fields.get(column)
        return f.caption if f else column.strip("[]")

    def frozen(self, tests):
        """A hidden column for filters that cannot follow their parameter on this sheet."""
        tr = dax.Translator(self.model, "column")
        text = " && ".join(filter_test(tr, f, column) for f, column in tests)
        for name, c in self.columns.items():
            if c["expression"] == text:
                return name
        return self.add("Kept at current parameter value", "boolean", text, hidden=True)

    def reads(self, fields):
        """The fields given and every field their columns read."""
        out, todo = set(), list(fields)
        while todo:
            name = todo.pop()
            if name not in out:
                out.add(name)
                todo += self.needs.get(name, ())
        return out

    def add(self, name, dtype, expression=None, **extra):
        name = self.names.get(name)
        self.columns[name] = {"name": name, "dtype": dtype, "expression": expression, **extra}
        return name

    def column(self, field_name):
        """DAX column for a row-level Tableau field, created on first use."""
        self.used[-1].add(field_name)
        if field_name in self.by_field:
            return self.by_field[field_name]
        f = self.model.field(field_name)
        if self.model.field_level(field_name) != "row":
            raise Unsupported(f"{f.caption} is an aggregate and cannot be a column")
        name = self.names.get(f.caption)
        self.by_field[field_name] = name
        fmt = number_format(f.fmt, f.dtype if f.dtype in dax.DATES else None)
        entry = {"name": name, "dtype": f.dtype, "expression": None, "format": fmt}
        if f.formula is None and not f.group_of:
            entry["source"] = field_name
            self.columns[name] = entry
            return name
        tr = dax.Translator(self.model, "column")
        self.used.append(set())
        try:
            if f.group_of:
                entry["expression"] = tr.group(f)
            else:
                entry["expression"] = tr.top(self.model.ast[field_name])
        except Unsupported:
            del self.by_field[field_name]
            self.names.taken.discard(name.lower())
            raise
        finally:
            self.needs[field_name] = self.used.pop()
        self.plan.formula_issues.setdefault((self.ds.name, field_name), []).extend(tr.issues)
        self.columns[name] = entry
        self._helpers()
        return name

    def _helpers(self):
        """Hidden columns the translator asked for."""
        for name, node in list(self.model.helpers.items()):
            if name not in self.columns:
                self.columns[name] = {"name": name, "dtype": self.model.dtype(node) or "string",
                                      "expression": "", "hidden": True}
                tr = dax.Translator(self.model, "column")
                self.columns[name]["expression"] = tr.value(node, "row")

    def display(self, inst, ws):
        """Columns to show for a dimension: [label] or [label, hidden sort key]."""
        f = self.model.field(inst.column)
        base = self.model.cref(self.column(inst.column))
        if inst.derivation in DATE_PARTS:
            key = (inst.column, inst.derivation)
            if key not in self.shown:
                suffix, label, order, dtype = DATE_PARTS[inst.derivation]
                blank = "IF(NOT ISBLANK(" + base + "), {})"
                caption = f"{f.caption} ({suffix})"
                sort = None
                if order:
                    sort = self.add(caption + " order", "integer", blank.format(order.format(base)),
                                    hidden=True)
                col = self.add(caption, dtype, blank.format(label.format(base)), sort_by=sort,
                               format="m/d/yyyy" if dtype == "date" else None)
                self.shown[key] = [c for c in (col, sort) if c]
            return self.shown[key]
        if inst.derivation != "None":
            raise Unsupported(f"date or bin level {inst.derivation}")
        order = ws.sorts.get((inst.ds, inst.name)) or ws.sorts.get((inst.ds, inst.column)) \
            or self.ds.sorts.get(inst.name) or self.ds.sorts.get(inst.column) or []
        if f.dtype in dax.DATES or (not order and not f.aliases):
            return [self.column(inst.column)]
        key = (inst.column, tuple(order))
        if key not in self.shown:
            self.shown[key] = self._relabel(f, base, order)
        return self.shown[key]

    def _relabel(self, f, base, order):
        lit = lambda m: dax.BLANK if m == "%null%" else dax.literal(m, f.dtype)
        sort = None
        if order:
            seen, arms = set(), []
            for i, member in enumerate(order):
                label = f.aliases.get(member, member)
                if label not in seen:       # members sharing a label must share a position
                    seen.add(label)
                    arms += [f"{base} == {lit(m)}, {i + 1}" for m in dict.fromkeys(order)
                             if f.aliases.get(m, m) == label]
            sort = self.add(f.caption + " order", "integer",
                            f"SWITCH(TRUE(), {', '.join(arms)}, {len(order) + 1})", hidden=True)
        arms = [f"{base} == {lit(k)}, {dax.quote_str(v or '')}" for k, v in f.aliases.items()]
        if arms:
            other = base if f.dtype == "string" else f'{base} & ""'
            text, dtype = f"SWITCH(TRUE(), {', '.join(arms)}, {other})", "string"
        else:
            text, dtype = base, f.dtype
        label = self.add(f.caption + " (shown)", dtype, text, sort_by=sort)
        return [c for c in (label, sort) if c]

    def filter_column(self, inst):
        """The column whose values match Tableau's filter members."""
        if inst.derivation in DATE_PARTS:
            shown = self.display(inst, _NO_SHEET)
            return shown[-1]
        if inst.derivation != "None":
            raise Unsupported(f"filter on {inst.derivation}")
        return self.column(inst.column)


def is_all(f):
    """A filter control with nothing excluded."""
    return f.kind == "categorical" and not f.members and f.low is None and f.condition is None \
        and f.top is None


def filter_test(tr, f, column):
    """A row-level filter as a DAX condition."""
    m, node = tr.m, ("field", column)
    if f.condition is not None:
        if f.tree is None:
            raise Unsupported("a filter formula that could not be read")
        tree = m.resolve(f.tree)
        if m.level(tree) != "row":
            raise Unsupported("a filter formula that uses an aggregate")
        return tr.true(tree, "row")
    if f.top:
        raise Unsupported("a top or bottom filter on the data source")
    if m.level(node) != "row":
        raise Unsupported("a filter on an aggregate")
    if tr.mixes_lod(node):
        raise Unsupported("a filter on a level-of-detail formula")
    dtype = m.field(column).dtype
    kind = {"string": "str", "boolean": "bool", "date": "date", "datetime": "date"}.get(dtype, "num")
    item = lambda v: (kind, v.lower() == "true" if kind == "bool" else v.strip("#")
                      if kind == "date" else v)
    if f.members:
        test = tr.true(("in", node, [item(v) for v in f.members if v != "%null%"]), "row") \
            if set(f.members) != {"%null%"} else "FALSE()"
        if "%null%" in f.members:
            test = f"({test} || ISBLANK({tr.value(node, 'row')}))"
        return f"NOT {test}" if f.exclude else test
    parts = [tr.true(("bin", op, node, item(v)), "row")
             for op, v in ((">=", f.low), ("<=", f.high)) if v]
    if not parts:
        raise Unsupported(f"{f.kind} filter")
    return f"({' && '.join(parts)})"


class _NoSheet:
    sorts, colors = {}, {}


_NO_SHEET = _NoSheet()


class Plan:
    def __init__(self, workbook, extra_personal=(), row_count=2000):
        self.wb, self.row_count = workbook, row_count
        self.scrub = privacy.Scrubber(workbook, extra_personal).run()
        self.formula_issues = {}            # (ds, field) -> [Issue]
        self.sheets = OrderedDict()         # worksheet name -> {"visual", "issues", "status"}
        self.notes = []
        self.status = {}                    # id of a filter or dashboard object -> (status, why)
        self.layout = OrderedDict()         # page name -> [difference]
        self.measure_names = Names()
        self.params = OrderedDict()
        self.tables = OrderedDict()
        self.table_names = Names()
        for p in workbook.parameters.values():
            table = self.table_names.get(p.caption)
            self.params[p.name] = {"table": table, "column": "Value", "param": p,
                                   "measure": self.measure_names.get(f"{p.caption} value")}
        for ds in workbook.datasources.values():
            self.tables[ds.name] = Table(ds, self.table_names.get(ds.caption), self)
            if ds.table_count > 1:
                self.notes.append(f"Data source \"{ds.caption}\" relates {ds.table_count} tables. "
                                  "They are flattened into one, so totals need checking.")

    def record(self, item, status, why=""):
        self.status[id(item)] = (status, why)

    # -- sheets -------------------------------------------------------------------

    def build(self):
        for ws in self.wb.worksheets:
            self.sheets[ws.name] = self._sheet(ws)
        pages = self._pages()
        tables = self._tables()             # after pages, which ask for more columns
        pages = self._refresh_defaults(pages)
        return {"name": self.wb.name, "tables": tables, "parameters": self._parameters(),
                "pages": pages}

    def _refresh_defaults(self, pages):
        """Slicer defaults may have changed when parameters were linked to made-up people."""
        defaults = {i["table"]: self._default(i["param"]) for i in self.params.values()}
        for page in pages:
            for v in page["visuals"]:
                if v["type"] == "slicer" and v["table"] in defaults:
                    v["default"] = defaults[v["table"]]
        return pages

    def _sheet(self, ws):
        issues, calcs = [], {}
        for t in self.tables.values():
            t.used = [set()]
        try:
            if not ws.datasources and not (ws.rows or ws.cols or ws.encodings):
                raise Unsupported("empty worksheet")
            sources = {r[0] for r in [*ws.rows, *ws.cols, *(r for _, r in ws.encodings)]
                       if r[0] in self.tables}
            if len(sources) > 1:
                raise Unsupported("data blending across data sources")
            if not sources:
                raise Unsupported("no fields on the sheet")
            sheet = Sheet(self, ws, self.tables[sources.pop()], issues)
            calcs = sheet.calcs
            visual = sheet.build()
            status = NEAR if any(i.level == "review" for i in issues) else OK
        except (Unsupported, F.FormulaError) as e:
            visual, status = None, NO
            issues.append(Issue("unsupported", str(e)))
        return {"visual": visual, "issues": issues, "status": status, "calcs": calcs}

    # -- pages --------------------------------------------------------------------

    def _pages(self):
        pages, placed = [], set()
        sheets = {w.name: w for w in self.wb.worksheets}
        for board in self.wb.dashboards:
            visuals, controls = [], []
            notes = self.layout[board.name] = []
            for z in board.zones:
                box = {"x": z.x * board.width, "y": z.y * board.height,
                       "w": z.w * board.width, "h": z.h * board.height}
                box["x"], box["y"] = max(box["x"], 0), max(box["y"], 0)
                box["w"] = min(box["w"], board.width - box["x"])
                visual = self._zone(z, sheets, placed, board)
                if visual and not (box["w"] > 0 and box["h"] > 0):
                    self.record(z, NO, "It has no size on the dashboard.")
                elif visual:
                    floor = {"slicer": 48, "text": 34}.get(visual["type"], 0)
                    if box["h"] < floor:
                        notes.append(f"{self.zone_name(z)}: {floor - box['h']:.0f} pixels taller, "
                                     "to reach Power BI's minimum height.")
                        box["h"] = floor
                        box["y"] = max(min(box["y"], board.height - floor), 0)
                    visuals.append({**visual, **box})
                    if z.kind == "filter":
                        controls.append((z, visuals[-1]))
            self._share_selection(visuals)
            for z, v in controls:
                self._control_status(z, v, visuals)
            self._layout_notes(board, notes, sheets)
            pages.append({"name": board.name, "width": board.width, "height": board.height,
                          "visuals": visuals, "interactions": self._interactions(board, visuals)})
        for ws in self.wb.worksheets:
            if ws.name not in placed:
                visual = self.sheets[ws.name]["visual"] or self._placeholder(ws.name)
                pages.append({"name": ws.name, "width": 1280, "height": 720, "visuals": [
                    {**visual, "x": 20, "y": 20, "w": 1240, "h": 680}]})
                notes = self.layout[f"Worksheet \"{ws.name}\", which is on no dashboard"] = [
                    "Shown on its own 1280 by 720 page. Tableau fits it to the window."]
                if ws.styling:
                    notes.append("Set by hand in Tableau, Power BI default here: "
                                 f"{', '.join(ws.styling)}.")
        return pages

    @staticmethod
    def zone_name(z):
        """How the report refers to a dashboard object."""
        if z.kind == "sheet":
            return f"Sheet \"{z.ref}\""
        if z.kind == "bitmap":
            return f"Image \"{re.split(r'[/\\\\]', z.ref or 'unnamed')[-1]}\""
        kind = {"filter": "Filter control", "paramctrl": "Parameter control", "text": "Text box",
                "title": "Dashboard title", "color": "Color legend"}.get(z.kind, z.kind.capitalize())
        found = reader.refs(z.ref)
        if found and z.kind != "color":
            return f"{kind} \"{z.label or found[0][1].strip('[]')}\""
        return f"{kind} at {z.x:.0%} across, {z.y:.0%} down"

    def _layout_notes(self, board, notes, sheets):
        """Every way the page will look different from the Tableau dashboard."""
        if board.automatic:
            notes.append(f"Fixed size of {board.width} by {board.height} here. Tableau resizes it "
                         "to the window.")
        if board.phone_layout == "generated":
            notes.append("Tableau makes a phone layout by itself. Power BI has none until one is "
                         "added.")
        elif board.phone_layout:
            notes.append("The phone layout designed in Tableau was not converted.")
        if board.background:
            notes.append("The dashboard background color was not converted.")
        for z in board.zones:
            name = self.zone_name(z)
            status, why = self.status.get(id(z), (NO, ""))
            if status == NO and z.kind != "sheet":
                notes.append(f"{name}: missing. {why}".strip())
                continue
            if z.kind == "color":
                notes.append(f"{name}: {why}")
            if z.styled and status != NO:
                notes.append(f"{name}: {', '.join(z.styled)} not kept.")
            if z.kind == "sheet" and status == NO:
                notes.append(f"{name}: a text box with the reason stands in its place.")
            elif z.kind == "sheet" and sheets[z.ref].styling:
                notes.append(f"{name}: set by hand in Tableau, Power BI default here: "
                             f"{', '.join(sheets[z.ref].styling)}.")

    def _control_status(self, z, slicer, visuals):
        """What a reader will notice about a filter control."""
        why = []
        if any(f.get("control") == slicer["control"] for v in visuals for f in v.get("filters", ())):
            why.append("The saved selection stays on the visuals, so this control can narrow it "
                       "but not widen it.")
        if z.mode == "dropdown":
            why.append("Tableau allows one value. Here CTRL and a click can pick several.")
        if not any(slicer["control"] in v.get("controls", ()) for v in visuals):
            why.append("No converted sheet on this page uses it.")
        self.record(z, NEAR if why else OK, " ".join(why))

    def _interactions(self, board, visuals):
        """Which visuals may filter which. Tableau links sheets only through actions, and a
        filter control affects only the sheets that use its field."""
        def linked(sheet):
            kinds = {a.kind for a in self.wb.actions
                     if a.dashboard == board.name and a.worksheet in (None, sheet)}
            return "Filter" if "tsl-filter" in kinds else \
                "Highlight" if "brush" in kinds else "NoFilter"
        out = []
        for i, a in enumerate(visuals):
            for j, b in enumerate(visuals):
                if i == j or "text" == a["type"] or "text" == b["type"]:
                    continue
                if a["type"] != "slicer":
                    mode = "NoFilter" if b["type"] == "slicer" else linked(a.get("sheet"))
                elif b["type"] == "slicer":
                    continue
                elif a.get("control") and a["control"] not in b.get("controls", ()):
                    mode = "NoFilter"
                else:
                    continue
                out.append((i, j, mode))
        return out

    def _share_selection(self, visuals):
        """A filter shown on the dashboard keeps its selection in the slicer, not in the visual,
        so the reader can change it."""
        for s in visuals:
            if s["type"] != "slicer" or not s.get("control"):
                continue
            using = [(v, f) for v in visuals for f in v.get("filters", ())
                     if f.get("control") == s["control"]]
            states = {repr({k: f.get(k) for k in ("kind", "values", "low", "high", "exclude")})
                      for _, f in using}
            sharing = [v for v in visuals if s["control"] in v.get("controls", ())]
            if len(states) != 1 or len(using) != len(sharing) or using[0][1]["exclude"] \
                    or using[0][1]["kind"] == "top":
                continue
            s["selection"] = using[0][1]
            for v, f in using:
                v["filters"] = [g for g in v["filters"] if g is not f]

    def _placeholder(self, name):
        why = self.sheets[name]["issues"][-1].text
        return {"type": "text", "text": f"{name}: not converted ({why})"}

    def _zone(self, z, sheets, placed, board):
        """The visual for a dashboard object, or None. Always records what became of it."""
        found = reader.refs(z.ref)
        z.label = None
        if found and found[0][0] in self.tables:
            ds, name = found[0]
            inst = next((w.instances[(ds, name)] for w in sheets.values()
                         if (ds, name) in w.instances), None)
            z.label = self.tables[ds].caption(inst.column if inst else name)
        self.record(z, OK)
        if z.kind == "sheet":
            if z.ref not in sheets:
                self.record(z, NO, "The workbook does not contain this sheet.")
                return None
            placed.add(z.ref)
            sheet = self.sheets[z.ref]
            if sheet["visual"] is None:
                self.record(z, NO, "Its worksheet was not converted.")
                return self._placeholder(z.ref)
            if sheet["status"] == NEAR:
                self.record(z, NEAR, "See its worksheet.")
            title = sheet["visual"]["title"]
            return {**sheet["visual"], "sheet": z.ref,
                    "title": title if z.show_title else {**title, "hidden": True}}
        if z.kind == "title":
            return {"type": "text", "text": board.name, "size": 18}
        if z.kind == "text":
            if z.text:
                return {"type": "text", "text": z.text}
            self.record(z, NO, "It is empty.")
            return None
        if z.kind == "bitmap":
            self.record(z, NO, "Images are not copied. Add it in Power BI.")
            return None
        if z.kind == "paramctrl":
            for ref in re.findall(r"\[[^\]]*\]$", z.ref or ""):
                if ref in self.params:
                    p = self.params[ref]
                    z.label = p["param"].caption
                    if p["param"].domain != "list":
                        self.record(z, NEAR, "A list of values to pick from. Tableau lets readers "
                                             "type or slide to a value.")
                    return {"type": "slicer", "table": p["table"], "column": p["column"],
                            "title": p["param"].caption, "single": True, "strict": True,
                            "default": self._default(p["param"]), "dtype": p["param"].dtype}
            self.record(z, NO, "The workbook does not define this parameter.")
            return None
        if z.kind == "filter":
            return self._slicer(z, board, sheets)
        if z.kind == "color":
            self.record(z, NEAR, "Power BI draws the legend inside the chart, not as its own box.")
        else:
            self.record(z, NO, f"No equivalent for a \"{z.kind}\" object.")
        return None

    def _slicer(self, z, board, sheets):
        found = reader.refs(z.ref)
        if not found or found[0][0] not in self.tables or found[0][1] in (MNAMES, MVALUES):
            self.record(z, NO, "A control that picks measures has no slicer equivalent.")
            return None
        ds, name = found[0]
        inst = next((ws.instances[(ds, name)] for ws in sheets.values()
                     if (ds, name) in ws.instances), reader.Instance(ds, name, name, "None"))
        table = self.tables[ds]
        try:
            if inst.derivation == "None" and table.model.field_level(inst.column) != "row":
                raise Unsupported("filter control on an aggregate")
            column = table.filter_column(inst) if inst.derivation == "None" \
                else table.display(inst, _NO_SHEET)[0]
        except Unsupported as e:
            self.record(z, NO, f"{e}.")
            return None
        return {"type": "slicer", "table": table.name, "column": column,
                "single": z.mode == "dropdown", "list": z.mode in ("checklist", "radiolist"),
                "title": table.ds.fields[inst.column].caption, "control": (ds, name),
                "dtype": table.columns[column]["dtype"]}

    # -- model output ---------------------------------------------------------------

    def _tables(self):
        out = []
        for dsn, t in self.tables.items():
            t._helpers()
            source = [c["source"] for c in t.columns.values() if "source" in c]
            if not source and not t.measures:
                continue
            personal = {f: k for (d, f), k in self.scrub.kinds.items() if d == dsn}
            sheets = [w for w in self.wb.worksheets if dsn in w.datasources or
                      any(r[0] == dsn for r in w.rows + w.cols)]
            data = synth.rows(t.ds, source, sheets, t.model.ast, self.wb.parameters, personal,
                              self.row_count)
            names = {c["source"]: c["name"] for c in t.columns.values() if "source" in c}
            out.append({"name": t.name, "columns": list(t.columns.values()),
                        "measures": list(t.measures.values()), "kept": t.model.kept,
                        "rows": {names[f]: values for f, values in data.items()}})
            self._link_parameters(dsn, data)
        return out

    def _link_parameters(self, dsn, data):
        """Parameters that pick a person offer the made-up people, so pages are not empty."""
        for name, link in self.scrub.param_fields.items():
            if link and link[0] == dsn and link[1] in data and name in self.params:
                p = self.params[name]["param"]
                people = list(dict.fromkeys(str(v) for v in data[link[1]]))[:200]
                wrap = (lambda v: f'"{v}"') if p.dtype == "string" else str
                p.members, p.value = [wrap(v) for v in people], wrap(people[0])

    def _default(self, p):
        return raw(p.value, p.dtype)

    def _parameters(self):
        out = []
        for info in self.params.values():
            p = info["param"]
            values = list(p.members)
            if p.domain != "list" or not values:
                values = self._span(p)
            if p.value and p.value not in values:
                values.insert(0, p.value)
            values = list(dict.fromkeys(raw(v, p.dtype) for v in values))
            default = dax.literal(p.value, p.dtype)
            ref = f"'{info['table']}'[{info['column']}]"
            out.append({"table": info["table"], "column": info["column"], "dtype": p.dtype,
                        "values": values, "measure": info["measure"],
                        "expression": f"SELECTEDVALUE({ref}, {default})"})
        return out

    @staticmethod
    def _span(p):
        value = p.value.strip("#\"")
        if p.dtype in ("date", "datetime"):
            m = re.match(r"(\d{4})-(\d\d)-(\d\d)", value)
            mid = date(*map(int, m.groups())) if m else date(2026, 1, 1)
            return [f"#{mid + timedelta(days=n)}#" for n in range(-366, 367)]
        if p.dtype in ("integer", "real") and p.low and p.high:
            low, high = float(p.low), float(p.high)
            step = float(p.step or 0) or max((high - low) / 100, 1)
            step = max(step, (high - low) / 1000)
            count = int((high - low) / step) + 1
            cast = int if p.dtype == "integer" else float
            return [str(cast(low + i * step)) for i in range(count)]
        if p.dtype == "boolean":
            return ["true", "false"]
        return [p.value]


class Sheet:
    """Build the visual for one worksheet."""

    def __init__(self, plan, ws, table, issues):
        self.plan, self.ws, self.t, self.issues = plan, ws, table, issues
        self.m = table.model
        self.rows = self._pills(ws.rows)
        self.cols = self._pills(ws.cols)
        self.marks = [(ch, p) for ch, r in ws.encodings for p in self._pills([r])]
        self.condition = None
        self.hidden = {(f.ds, reader.instance(ws, (f.ds, f.instance)).column)
                       for f in ws.filters if f.hide}
        self.unhide = set()
        self.cond_key = ()
        self.calcs = {}                     # pill name -> (status, why) for table calculations
        self.shown = set()                  # pill names that reached the visual

    def review(self, text):
        issue = Issue("review", text)
        if issue not in self.issues:
            self.issues.append(issue)

    def _pills(self, refs):
        out = []
        for ref in refs:
            if ref[1] == MNAMES:
                out.append(MNAMES)
            elif ref[1] == MVALUES:
                out.append(MVALUES)
            elif ref[0] in self.plan.tables:
                inst = reader.instance(self.ws, ref)
                m = re.match(r"\[\w+:(.*):\w+(?::\d+)?\]$", inst.column)
                if inst.column not in self.t.ds.fields and m:
                    raise Unsupported(f"generated field {inst.column}")
                out.append(inst)
        return out

    def is_measure(self, p):
        if p == MVALUES:
            return True
        if p == MNAMES:
            return False
        if p.column.startswith(dax.ROW_COUNT):
            return True
        if p.derivation in AGG_NAMES or p.derivation == "User" or p.calc:
            return True
        if p.derivation in DATE_PARTS:
            return False
        if self.m.field_level(p.column) != "row":
            return True
        f = self.m.field(p.column)
        return f.role == "measure" and f.dtype in dax.NUMERIC and \
            (p.name.endswith(":qk]") or p.name == p.column)

    def dims(self, pills):
        return [p for p in pills if p != MNAMES and not self.is_measure(p)]

    def values(self, pills):
        return [p for p in pills if self.is_measure(p)]

    # -- filters ----------------------------------------------------------------------

    def has_table_calc(self):
        pills = self.rows + self.cols + [p for _, p in self.marks] + self._pills(self.ws.measure_values)
        return any(p.calc or self.m.field_level(p.column) == "tablecalc" for p in pills
                   if p not in (MNAMES, MVALUES))

    def filters(self):
        if self.t.lost_filters:             # never show numbers that a lost filter would change
            raise Unsupported("data source filter on " + ", ".join(self.t.lost_filters))
        out, tests, moving = [], list(self.t.param_filters), []
        for f in self.ws.filters:
            status, why = OK, ""
            inst = reader.instance(self.ws, (f.ds, f.instance))
            if f.ds != self.t.ds.name:
                status, why = NO, "It filters a different data source than the sheet shows."
            elif f.instance.startswith(("[Action ", "[Tooltip ")):
                status, why = NEAR, "Set by clicking another sheet. Power BI's own cross-filtering " \
                                    "stands in for it, starting with nothing selected."
            elif is_all(f):
                pass                        # a control with nothing excluded
            elif f.everything:
                status, why = NO, "A filter on empty values was not applied."
            else:
                if f.context:
                    status, why = NEAR, "Context filter: FIXED formulas on this sheet ignore it here."
                if f.hide and self.has_table_calc():
                    status, why = NEAR, "Hidden members are left out but still counted in table " \
                                        "calculations. Confirm one in Tableau."
                row_level = inst.derivation == "None" and self.m.field_level(inst.column) == "row"
                if f.condition is not None or (
                        row_level and self.m.uses_param(("field", inst.column))):
                    tests.append((f, inst.column))
                    moving.append(f)
                    if f.condition is not None:
                        status, why = NEAR, "A filter by formula. It is tested on each row here, " \
                                            "and on each member in Tableau."
                else:
                    out.append(self.one_filter(inst, f))
                    if f.top:
                        status, why = NEAR, "Top or bottom filter. Tableau picks the members before " \
                                            "other filters, Power BI after them."
            self.plan.record(f, status, why)
            if status != OK:
                self.review(f"Filter on \"{self.t.caption(inst.column)}\": {why}")
        if tests and self.has_table_calc():
            why = "Fixed at the current parameter value, because the sheet has a table calculation."
            out.append({"exclude": False, "column": self.t.frozen(tests), "dtype": "boolean",
                        "kind": "in", "values": ["true"]})
            for f in moving:
                self.plan.record(f, NEAR, why)
            self.review("Filters that use a parameter: " + why)
        elif tests:
            self.condition = self._condition(tests)
        return out

    def one_filter(self, inst, f):
        spec = {"exclude": f.exclude, "control": (f.ds, f.instance)}
        if f.top:
            return self.top_filter(inst, f)
        if self.is_measure(inst) and not (inst.derivation == "None" and not inst.calc):
            spec["measure"] = self.measure(inst)
            spec["dtype"] = "real"
        else:
            spec["column"] = self.t.filter_column(inst)
            spec["dtype"] = self.t.columns[spec["column"]]["dtype"]
        if f.kind == "categorical" and f.members:
            spec.update(kind="in", values=[None if m == "%null%" else m for m in f.members])
        elif f.kind in ("quantitative", "categorical") and (f.low or f.high):
            spec.update(kind="range", low=f.low, high=f.high)
        else:
            raise Unsupported(f"{f.kind} filter")
        return spec

    def top_filter(self, inst, f):
        """Tableau's "Top 10 by" filter."""
        count, end, text, direction = f.top
        if not (count or "").isdigit() or end not in ("top", "bottom") or f.tree is None:
            raise Unsupported("top filter with a computed size")
        tree = self.m.resolve(f.tree)
        if self.m.level(tree) != "agg":
            raise Unsupported("top filter that is not ranked by an aggregate")
        tr = dax.Translator(self.m, "measure")
        expression = tr.value(tree, "agg")
        self.t._helpers()
        self.issues.extend(i for i in tr.issues if i not in self.issues)
        key = ("top", expression)
        if key not in self.t.measures:
            name = self._free(f"Rank {self.t.caption(inst.column)} by")
            self.t.measures[key] = {"name": name, "expression": expression, "format": None,
                                    "dtype": "real", "hidden": True}
        column = self.t.filter_column(inst)
        return {"exclude": False, "control": (f.ds, f.instance), "column": column, "kind": "top",
                "dtype": self.t.columns[column]["dtype"], "count": int(count),
                "by": self.t.measures[key]["name"],
                "descending": (direction == "DESC") is (end == "top")}

    def _condition(self, tests):
        """Row-level filters that follow a parameter, as DAX applied inside each measure."""
        tr = dax.Translator(self.m, "measure")
        parts = [filter_test(tr, f, column) for f, column in tests]
        self.t._helpers()
        self.issues.extend(i for i in tr.issues if i not in self.issues)
        self.cond_key = tuple(parts)
        return " && ".join(parts)

    # -- measures ----------------------------------------------------------------------

    def addressing(self, calc):
        """Dimensions a table calculation runs along, as DAX columns."""
        rows, cols = self.dims(self.rows), self.dims(self.cols)
        on_rows, on_cols = bool(self.values(self.rows)), bool(self.values(self.cols))
        shelf = [p for p in self.rows + self.cols if p != MVALUES]
        marks = [p for ch, p in self.marks if ch != "tooltip" and p not in (MNAMES, MVALUES)
                 and not self.is_measure(p) and p not in shelf]
        kind = calc.ordering
        if kind == "Field" or calc.order_fields:
            along = []
            for ref in calc.order_fields:
                if ref[1] == MNAMES:
                    raise Unsupported("table calculation along Measure Names")
                along.append(reader.instance(self.ws, ref))
        elif kind == "Rows":                # Tableau's "Table (across)"
            along = cols + (marks if on_cols else [])
        elif kind == "Columns":             # "Table (down)"
            along = rows + (marks if on_rows else [])
        elif kind == "RowInPane":
            along = cols[-1:] + (marks if on_cols else [])
        elif kind == "ColumnInPane":
            along = rows[-1:] + (marks if on_rows else [])
        elif kind == "Table":
            along = rows + cols + marks
        elif kind == "Pane":
            along = rows[-1:] + cols[-1:] + marks
        elif kind == "CellInPane":
            along = marks
        else:
            raise Unsupported(f"table calculation direction {kind}")
        if kind != "Field" and marks:
            self.review(f"Check the direction of the table calculation ({kind}) with color or "
                        "detail fields on the sheet.")
        out = []
        for p in along:
            if self.is_measure(p):
                continue
            shown = [self.m.cref(c) for c in self.t.display(p, self.ws)]
            pair = (shown[0], shown[1] if len(shown) > 1 else None)
            if pair not in out:
                out.append(pair)
            if (p.ds, p.column) in self.hidden:
                self.unhide.update([*shown, self.m.cref(self.t.column(p.column))])
        return out

    def measure(self, p):
        """Name of the measure for a pill, noting how well a table calculation carried over."""
        self.shown.add(p.name)
        if not (p.calc or self.m.field_level(p.column) == "tablecalc"):
            return self._measure(p)
        before = len(self.issues)
        try:
            name = self._measure(p)
        except Unsupported as e:
            self.calcs[p.name] = (NO, f"{e}.")
            raise
        why = " ".join(i.text for i in self.issues[before:] if i.level == "review")
        if p.name not in self.calcs:
            self.calcs[p.name] = (NEAR if why else OK, why)
        return name

    def _measure(self, p):
        """The measure for a pill, created on first use."""
        f = self.m.field(p.column)
        level = self.m.field_level(p.column)
        along = self.addressing(p.calc) if p.calc else None
        key = (p.column, p.derivation, p.calc and (p.calc.kind, tuple(along), p.calc.offset),
               self.cond_key, tuple(sorted(self.unhide)) if p.calc else ())
        if key in self.t.measures:
            known = self.t.measures[key]
            self.issues.extend(i for i in known["issues"] if i not in self.issues)
            self.t.used[0] |= known["used"]
            return known["name"]
        self.t.used.append(set())
        try:
            return self._new_measure(p, f, level, along, key)
        finally:
            self.t.used[0] |= self.t.used.pop()

    def _new_measure(self, p, f, level, along, key):
        if p.calc_count > 1:
            raise Unsupported("secondary table calculation")
        tr = dax.Translator(self.m, "measure", along, self.unhide)
        node = ("field", p.column)
        if level == "row":
            name = AGG_NAMES.get(p.derivation)
            if p.derivation == "None":
                name = "SUM"
                tr.note("review", f"\"{f.caption}\" is not aggregated in Tableau. It is summed here.")
            if name is None:
                raise Unsupported(f"aggregation {p.derivation}")
            base = tr.agg(name, [node])
            label = f"{AGG_LABELS.get(p.derivation, name.capitalize())} of {f.caption}"
            if p.column.startswith(dax.ROW_COUNT):
                label = "Row count"
        else:
            if level == "tablecalc" and along is None:
                raise Unsupported(f"table calculation {f.caption} without a direction")
            base = tr.value(self.m.ast[p.column], "agg")
            label = f.caption
        if self.condition:
            if level == "tablecalc":
                raise Unsupported("table calculation on a sheet filtered by a parameter formula")
            base = f"CALCULATE({base}, KEEPFILTERS(FILTER({self.m.tref()}, {self.condition})))"
        percent = False
        if p.calc and p.calc.kind:
            base = tr.quick(p.calc, base)
            label = f"{CALC_LABELS.get(p.calc.kind, p.calc.kind)} {label}"
            percent = p.calc.kind in ("PctTotal", "PctDiff")
        self.issues.extend(i for i in tr.issues if i not in self.issues)
        self.plan.formula_issues.setdefault((self.t.ds.name, p.column), []).extend(tr.issues)
        dtype = "integer" if p.derivation in ("Count", "CountD") and not p.calc else \
            (f.dtype if p.derivation in ("Sum", "Min", "Max", "User", "Attribute") else "real")
        fmt = number_format(self.ws.formats.get((p.ds, p.name)) or (None if p.calc else f.fmt))
        fmt = fmt or ("0.0%" if percent else number_format(None, dtype))
        label = self._free(label)
        self.t._helpers()
        self.t.measures[key] = {"name": label, "expression": base, "format": fmt, "dtype": dtype,
                                "issues": list(tr.issues), "used": set(self.t.used[-1])}
        return label

    def _free(self, label):
        """Measure names must differ from every measure and from columns of the same table."""
        name = self.plan.measure_names.get(label)
        while name.lower() in self.t.names.taken:
            name = self.plan.measure_names.get(name + " measure")
        self.t.names.taken.add(name.lower())
        return name

    # -- visual -----------------------------------------------------------------------

    def all_measures(self):
        out = []
        pills = self.rows + self.cols + [p for ch, p in self.marks if ch != "lod"]
        for p in pills:
            if p == MVALUES:
                out += self._pills(self.ws.measure_values)
            elif p != MNAMES and self.is_measure(p):
                out.append(p)
        return out

    def mark(self):
        kinds = [k for k in self.ws.marks if k]
        kind = kinds[0] if kinds else "Automatic"
        if kind != "Automatic":
            return kind
        axis = self.values(self.rows) + self.values(self.cols)
        if MVALUES in axis or not axis:
            return "Text"
        if self.values(self.rows) and self.values(self.cols):
            return "Circle"
        dates = [p for p in self.dims(self.rows + self.cols)
                 if p.name.endswith(":qk]") and self.m.dtype(("field", p.column)) in dax.DATES]
        return "Line" if dates else "Bar"

    def ref(self, p, role_measure=False):
        if role_measure:
            return {"measure": self.measure(p), "table": self.t.name}
        self.shown.add(p.name)
        return {"column": self.t.display(p, self.ws)[0], "table": self.t.name}

    def _leftovers(self):
        """Nothing on a shelf may vanish without a word."""
        for ch, p in [*(("shelf", p) for p in self.rows + self.cols), *self.marks]:
            if p not in (MNAMES, MVALUES) and p.name not in self.shown:
                self.shown.add(p.name)
                place = {"lod": "Detail", "shelf": "a shelf"}.get(ch, ch.capitalize())
                self.review(f"\"{self.t.caption(p.column)}\" on {place} was not converted.")
        for name in sorted(self.t.reads(self.t.used[0])):
            for i in self.plan.formula_issues.get((self.t.ds.name, name), ()):
                if i.level == "review" and all(i.text != known.text for known in self.issues):
                    self.review(f"Formula \"{self.t.caption(name)}\": {i.text}")

    def build(self):
        kind = self.mark()
        if kind in MAP_MARKS:
            raise Unsupported("filled map or custom polygon")
        filters = self.filters()
        for extra in self.ws.extras:
            self.review(f"The {extra} was not converted.")
        color = [p for ch, p in self.marks if ch == "color"]
        roles = OrderedDict()
        axis_r, axis_c = self.values(self.rows), self.values(self.cols)
        names_used = MNAMES in self.rows + self.cols or MVALUES in axis_r + axis_c
        if kind in ("Text", "Square") or names_used or not (axis_r or axis_c):
            visual = self._matrix(roles, color)
        elif axis_r and axis_c:
            visual = self._scatter(roles, color, axis_r, axis_c)
        else:
            visual = self._chart(kind, roles, color, axis_r, axis_c)
        if self.condition and not self.all_measures():
            filters.append({"measure": self._rows_shown(), "dtype": "integer", "kind": "range",
                            "low": "1", "high": None, "exclude": False})
        visual.update(roles=roles, filters=filters, table=self.t.name,
                      controls=[(f.ds, f.instance) for f in self.ws.filters],
                      title=self._title(), colors=self._colors(color), sort=self._sort(roles))
        self._leftovers()
        return visual

    def _rows_shown(self):
        key = ("rows shown", self.cond_key)
        if key not in self.t.measures:
            self.t.measures[key] = {
                "name": self._free("Rows shown"), "format": "#,0", "dtype": "integer",
                "expression": f"COUNTROWS(FILTER({self.m.tref()}, {self.condition}))"}
        return self.t.measures[key]["name"]

    def _title(self):
        """Plain text, or a measure when the Tableau title shows live values."""
        text = (self.ws.title or "<Sheet Name>").replace("\u00c6", " ")
        text = re.sub(r"<\s*Sheet Name\s*>", lambda _: self.ws.name, text)
        parts, live, pos = [], False, 0
        for m in re.finditer(r"<([^<>]*)>", text):
            parts.append(dax.quote_str(text[pos:m.start()]))
            pos = m.end()
            value = self._title_value(m[1])
            if value:
                live = True
                parts.append(value)
        parts.append(dax.quote_str(text[pos:]))
        parts = [p for p in parts if p != '""']
        if not live:
            plain = re.sub(r"\s+", " ", re.sub(r"<[^<>]*>", "", text)).strip()
            return {"text": plain or self.ws.name}
        key = ("title", self.ws.name)
        self.t.measures[key] = {"name": self._free(f"Title of {self.ws.name}"), "format": None,
                                "dtype": "string", "expression": " & ".join(parts)}
        return {"measure": self.t.measures[key]["name"], "table": self.t.name,
                "text": self.ws.name}

    def _title_value(self, text):
        for ds, name in reader.refs(text):
            try:
                if ds == "Parameters":
                    return f"[{self.plan.params[name]['measure']}]"
                p = reader.instance(self.ws, (ds, name))
                if self.is_measure(p):
                    return f"[{self.measure(p)}]"
                column = self.m.cref(self.t.display(p, self.ws)[0])
                return f'SELECTEDVALUE({column}, "All")'
            except (Unsupported, KeyError):
                break
        self.review("Part of the title could not be converted.")
        return None

    def _colors(self, color):
        for p in color:
            if p in (MNAMES, MVALUES) or self.is_measure(p):
                continue
            found = self.ws.colors.get((p.ds, p.name)) or self.t.ds.colors.get(p.name)
            if found and p.derivation == "None":
                f = self.m.field(p.column)
                column = self.t.display(p, self.ws)[0]
                return {"column": column, "dtype": self.t.columns[column]["dtype"],
                        "map": {f.aliases.get(m, m): c for m, c in found.items() if m != "%null%"}}
        return None

    def _sort(self, roles):
        for ref, direction, by in self.ws.computed_sorts:
            p = reader.instance(self.ws, by or ref)
            if not by:                      # by its own values; ascending is already the default
                if direction != "DESC" or p.column not in self.t.ds.fields:
                    continue
                shown = {"column": self.t.display(p, self.ws)[0], "table": self.t.name}
                if shown in (roles.get("Category") or roles.get("Rows") or [])[:1]:
                    return {"ref": shown, "descending": True}
                self.review(f"\"{self.t.caption(p.column)}\" runs from high to low in Tableau, and "
                            "low to high here.")
                continue
            try:
                if self.is_measure(p):
                    return {"ref": self.ref(p, True), "descending": direction == "DESC"}
            except Unsupported:
                pass
            self.review("A sort by another field was not converted.")
        return None

    def _tips(self, used):
        out = []
        for ch, p in self.marks:
            if ch in ("tooltip", "text", "lod") and p not in (MNAMES, MVALUES) \
                    and self.is_measure(p):
                ref = self.ref(p, True)
                if ref not in used and ref not in out:
                    out.append(ref)
        return out

    def _unique(self, refs):
        out = []
        for r in refs:
            if r not in out:
                out.append(r)
        return out

    def _matrix(self, roles, color):
        rows = self._unique([self.ref(p) for p in self.dims(self.rows)])
        cols = self._unique([self.ref(p) for p in self.dims(self.cols)])
        values = []
        for p in self.all_measures():
            if p.derivation == "None" and not p.calc and self.m.field_level(p.column) == "row":
                rows = self._unique([*rows, self.ref(p)])
                continue
            values.append(self.ref(p, True))
        text = [p for ch, p in self.marks if ch == "text" and p not in (MNAMES, MVALUES)
                and not self.is_measure(p)]
        for p in text:
            ref = self.ref(p)
            if ref not in rows + cols:
                rows.append(ref)
        shaded = [self.ref(p, True) for p in color if p != MNAMES and p != MVALUES
                  and self.is_measure(p)]
        values = self._unique(values)
        on_rows = MNAMES in self.rows
        if not values and not cols:
            if not rows:
                raise Unsupported("the sheet shows no fields Power BI can display")
            roles["Values"] = rows
            return {"type": "table"}
        if not values:
            raise Unsupported("crosstab of dimensions with no value")
        if not rows and not cols:
            roles["Values"] = values
            return {"type": "cards"}
        roles["Rows"], roles["Columns"], roles["Values"] = rows, cols, values
        paint = None if shaded else self._paint(color)
        if shaded:
            self.review("The color scale uses a standard light-to-dark blue.")
        return {"type": "matrix", "on_rows": on_rows, "shade": shaded[0] if shaded else None,
                "paint": paint, "paint_text": self.mark() == "Text"}

    def _paint(self, color):
        """A measure returning the cell color, for sheets colored by category."""
        found = self._colors(color)
        if not found:
            if self.dims(color):
                self.review("Cell colors by category were not converted. The file does not name "
                            "the colors.")
            return None
        ref = self.m.cref(found["column"])
        arms = ", ".join(f"{dax.literal(m, found['dtype'])}, {dax.quote_str(c)}"
                         for m, c in found["map"].items())
        key = ("paint", found["column"], arms)
        if key not in self.t.measures:
            self.t.measures[key] = {
                "name": self._free(f"Color of {found['column']}"), "dtype": "string",
                "format": None, "hidden": True,
                "expression": f"SWITCH(SELECTEDVALUE({ref}), {arms})"}
        return {"measure": self.t.measures[key]["name"], "table": self.t.name}

    def _scatter(self, roles, color, axis_r, axis_c):
        for p in axis_r + axis_c:
            if p.derivation == "None" and re.search(r"lat|lon|lng", p.column, re.I):
                raise Unsupported("map of points")
        details = [p for ch, p in self.marks if ch in ("lod", "text") and p not in (MNAMES, MVALUES)
                   and not self.is_measure(p)]
        found = self._unique([self.ref(p) for p in self.dims(self.rows + self.cols) + details])
        roles["Category"] = found[:1]
        if len(found) > 1:
            self.review("Only one field splits the points here.")
        roles["X"] = [self.ref(axis_c[0], True)]
        roles["Y"] = [self.ref(axis_r[0], True)]
        roles["Series"] = [self.ref(p) for p in self.dims(color)][:1]
        roles["Size"] = [self.ref(p, True) for ch, p in self.marks
                         if ch == "size" and p != MVALUES and self.is_measure(p)][:1]
        if len(self.dims(color)) > 1:
            self.review("Only one color field was converted.")
        if len(axis_r) > 1 or len(axis_c) > 1:
            self.review("Only the first measure on each axis was converted.")
        return {"type": "scatter"}

    def _chart(self, kind, roles, color, axis_r, axis_c):
        vertical = bool(axis_r)
        axis = axis_r or axis_c
        along = self.dims(self.cols if vertical else self.rows)
        across = self.dims(self.rows if vertical else self.cols)
        marks = [k for k in self.ws.marks if k]
        roles["Category"] = self._unique([self.ref(p) for p in along])
        roles["Y"] = [self.ref(axis[0], True)]
        combo = len(axis) == 2 and vertical and "Line" in marks and "Bar" in marks
        if combo:
            roles["Y2"] = [self.ref(axis[1], True)]
        elif len(axis) > 1:
            roles["Y"] += [r for r in (self.ref(p, True) for p in axis[1:]) if r not in roles["Y"]]
            self.review("Several measures share one axis here. Tableau drew them side by side.")
        series = self._unique([self.ref(p) for p in self.dims(color)])
        details = [self.ref(p) for ch, p in self.marks if ch in ("lod", "text")
                   and p not in (MNAMES, MVALUES) and not self.is_measure(p)]
        series = [r for r in series if r not in roles["Category"]]
        shared = [r for r in [self.ref(p) for p in self.dims(color)] if r in roles["Category"]]
        if not series and kind == "Line":
            series = [r for r in details if r not in roles["Category"]]
        if len(series) > 1 or (len(roles["Y"]) > 1 and series):
            self.review("Only one color field was converted.")
            series = series[:1] if len(roles["Y"]) == 1 else []
        if not roles["Category"]:
            if not series:                  # one total, drawn by Tableau as a single bar
                roles["Values"] = roles.pop("Y")
                del roles["Category"]
                self.review("A single bar with no categories is shown as a number.")
                return {"type": "cards"}
            roles["Category"], series, shared = series, [], series
        roles["Series"] = series
        small = self._unique([self.ref(p) for p in across])
        if small:
            roles["Rows"] = small[:1]
            if len(small) > 1:
                self.review("Only one field splits the chart into panels here.")
        measured = [p for p in color if p not in (MNAMES, MVALUES) and self.is_measure(p)]
        if measured:
            self.review("A color scale based on a measure was not converted.")
        roles["Tooltips"] = self._tips(roles["Y"] + roles.get("Y2", []))
        if kind in ("Bar", "GanttBar", "Automatic"):
            shape = "column" if vertical else "bar"
        elif kind == "Line":
            shape = "line"
            if not vertical:
                self.review("Tableau drew this line vertically. Power BI lines run left to right.")
        elif kind == "Area":
            shape = "area"
        elif kind in ("Circle", "Shape"):
            shape = "column" if vertical else "bar"
            self.review(f"{kind} marks are drawn as bars.")
        elif kind == "Pie":
            shape = "pie"
        else:
            raise Unsupported(f"{kind} marks")
        labels = any(ch == "text" and p not in (MNAMES,) and (p == MVALUES or self.is_measure(p))
                     for ch, p in self.marks)
        return {"type": "combo" if combo else shape, "labels": labels,
                "color_category": bool(shared)}
