"""Translate Tableau formulas to DAX.

The two languages disagree in ways that give wrong numbers without an error:

* A comparison with a Tableau null is unknown, so an IF test fails. DAX treats
  BLANK as 0 or "". Conditions are therefore translated twice, as "is true" and
  "is false", with explicit blank checks.
* null + 1 is null in Tableau and 1 in DAX, so additions are guarded.
* SUM or AVG over a FIXED expression counts each group once in Tableau, not once
  per source row, so those aggregates iterate over distinct groups.
* A calculated column cannot follow a parameter. Row-level formulas that use one
  are written inline inside measures, where they can.

Anything the translator cannot reproduce raises Unsupported. Anything it
approximates is recorded as an issue, so a difference is never silent.
"""
import re
from dataclasses import dataclass

from . import formula as F


class Unsupported(Exception):
    """This Tableau feature has no translation here."""


@dataclass(frozen=True)
class Issue:
    level: str      # "review" (may differ from Tableau) or "info"
    text: str


AGGS = {"SUM", "AVG", "MIN", "MAX", "COUNT", "COUNTD", "MEDIAN", "STDEV", "STDEVP",
        "VAR", "VARP", "PERCENTILE", "ATTR"}
TABLE_CALCS = {"INDEX", "SIZE", "FIRST", "LAST", "LOOKUP", "TOTAL", "PREVIOUS_VALUE",
               "RANK", "RANK_DENSE", "RANK_MODIFIED", "RANK_UNIQUE", "RANK_PERCENTILE"}
# Aggregates that change when a value is repeated on every row of its group.
REPEAT_SENSITIVE = {"SUM", "AVG", "COUNT", "MEDIAN", "STDEV", "STDEVP", "VAR", "VARP", "PERCENTILE"}
COLUMN_AGG = {"SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNTA",
              "COUNTD": "DISTINCTCOUNTNOBLANK", "MEDIAN": "MEDIAN", "STDEV": "STDEV.S",
              "STDEVP": "STDEV.P", "VAR": "VAR.S", "VARP": "VAR.P"}
ITER_AGG = {"SUM": "SUMX", "AVG": "AVERAGEX", "MIN": "MINX", "MAX": "MAXX", "COUNT": "COUNTAX",
            "MEDIAN": "MEDIANX", "STDEV": "STDEVX.S", "STDEVP": "STDEVX.P", "VAR": "VARX.S",
            "VARP": "VARX.P"}
INVERSE = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
WEEKDAYS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
NUMERIC = {"integer", "real"}
DATES = {"date", "datetime"}
BLANK = "BLANK()"
ROW_COUNT = "[__tableau_internal_object_id__]"


def is_table_calc(name):
    return name in TABLE_CALCS or name.startswith(("WINDOW_", "RUNNING_"))


def quote_str(text):
    lines = ['"' + t.replace('"', '""') + '"' for t in re.split(r"\r\n|\r|\n", text)]
    return lines[0] if len(lines) == 1 else "(" + " & UNICHAR(10) & ".join(lines) + ")"


def literal(value, dtype):
    """A Tableau literal such as "All", 5, true or #2024-01-31# as DAX."""
    value = (value or "").strip()
    if dtype == "string":
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1].replace('\\"', '"')
        return quote_str(value)
    if not value or value.lower() == "null":
        return BLANK
    if dtype in DATES:
        return date_literal(value.strip("#"))
    if dtype == "boolean":
        return "TRUE()" if value.lower() == "true" else "FALSE()"
    return value


def date_literal(text):
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    if not m:
        us = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})$", text)
        if not us:
            raise Unsupported(f"date literal {text!r}")
        return f"DATE({us[3]}, {int(us[1])}, {int(us[2])})"
    out = f"DATE({m[1]}, {int(m[2])}, {int(m[3])})"
    if m[4]:
        out += f" + TIME({int(m[4])}, {int(m[5])}, {int(m[6] or 0)})"
        return f"({out})"
    return out


class Model:
    """What the translator needs to know about one flat table.

    fields      {tableau_name: reader.Field}
    parameters  {tableau_name: reader.Parameter}
    column      tableau_name -> DAX column name
    param_measure  tableau_name -> DAX measure name
    """

    def __init__(self, table, fields, parameters, column, param_measure):
        self.table = table
        self.fields = fields
        self.parameters = parameters
        self.column_name = column
        self.param_measure = param_measure
        self.ast = {}
        self.errors = {}
        self.helpers = {}           # helper column name -> row-level syntax tree
        self.kept = None            # column that is true for rows the data source filters keep
        for name, f in fields.items():
            if f.formula is None:
                continue
            try:
                tree = f.ast or F.parse(f.formula)
                self.ast[name] = self.resolve(tree)
            except F.FormulaError as e:
                self.errors[name] = str(e)
        self._level, self._param = {}, {}

    def resolve(self, node):
        """Read [Name] as a parameter when only a parameter has that name."""
        if node[0] == "field" and node[1] not in self.fields and node[1] in self.parameters:
            return ("param", node[1])
        return F.rebuild(node, self.resolve)

    def tref(self):
        return "'" + self.table.replace("'", "''") + "'"

    def cref(self, column):
        return f"{self.tref()}[{column.replace(']', ']]')}]"

    def field(self, name):
        if name not in self.fields:
            raise Unsupported(f"field {name} is not defined in the workbook")
        f = self.fields[name]
        if f.unsupported:
            raise Unsupported(f"{f.unsupported} ({f.caption})")
        if name in self.errors:
            raise Unsupported(f"formula of {f.caption}: {self.errors[name]}")
        return f

    def level(self, node):
        """"row", "agg" or "tablecalc"."""
        if node[0] == "field":
            name = node[1]
            if name not in self.ast:
                return "row"
            if name not in self._level:
                self._level[name] = "cycle"
                self._level[name] = self.level(self.ast[name])
            if self._level[name] == "cycle":
                raise Unsupported("circular calculated field")
            return self._level[name]
        if node[0] == "lod":
            return "row"
        found = "row"
        if node[0] == "call":
            if is_table_calc(node[1]):
                return "tablecalc"
            if node[1] in AGGS and not (node[1] in ("MIN", "MAX") and len(node[2]) == 2):
                found = "agg"
        for child in F.children(node):
            sub = self.level(child)
            if sub == "tablecalc":
                return sub
            if sub == "agg":
                found = "agg"
        return found

    def uses_param(self, node):
        if node[0] == "param":
            return True
        if node[0] == "field":
            name = node[1]
            f = self.fields.get(name)
            if f is not None and f.group_of:
                return self.uses_param(("field", f.group_of))
            if name not in self.ast:
                return False
            if name not in self._param:
                self._param[name] = False
                self._param[name] = self.uses_param(self.ast[name])
            return self._param[name]
        return any(self.uses_param(c) for c in F.children(node))

    def field_level(self, name):
        return self.level(("field", name))

    def dtype(self, node):
        kind = node[0]
        if kind == "num":
            return "integer" if node[1].isdigit() else "real"
        if kind == "str":
            return "string"
        if kind == "date":
            return "datetime" if ":" in node[1] else "date"
        if kind == "bool" or kind == "in":
            return "boolean"
        if kind == "field":
            return self.fields[node[1]].dtype if node[1] in self.fields else None
        if kind == "param":
            p = self.parameters.get(node[1])
            return p.dtype if p else None
        if kind == "un":
            return "boolean" if node[1] == "NOT" else self.dtype(node[2])
        if kind == "bin":
            op = node[1]
            if op in INVERSE or op in ("AND", "OR"):
                return "boolean"
            a, b = self.dtype(node[2]), self.dtype(node[3])
            if op == "+" and "string" in (a, b):
                return "string"
            if op in "+-" and a in DATES:
                return "integer" if b in DATES else a
            if op == "+" and b in DATES:
                return b
            return "integer" if a == b == "integer" and op != "/" else "real"
        if kind == "if":
            return self._first([v for _, v in node[1]] + [node[2]])
        if kind == "case":
            return self._first([v for _, v in node[2]] + [node[3]])
        if kind == "lod":
            return self.dtype(node[3])
        if kind == "call":
            return self._call_type(node[1], node[2])
        return None

    def _first(self, nodes):
        found = [self.dtype(n) for n in nodes if n is not None]
        found = [d for d in found if d]
        return "real" if set(found) == NUMERIC else (found[0] if found else None)

    def _call_type(self, name, args):
        if name in ("STR", "LEFT", "RIGHT", "MID", "UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM",
                    "REPLACE", "SPLIT", "DATENAME", "CHAR", "SPACE"):
            return "string"
        if name in ("COUNT", "COUNTD", "INT", "LEN", "FIND", "YEAR", "MONTH", "DAY", "QUARTER",
                    "WEEK", "DATEPART", "DATEDIFF", "INDEX", "SIZE", "FIRST", "LAST", "RANK",
                    "RANK_DENSE", "FLOOR", "CEILING", "SIGN", "ASCII"):
            return "integer"
        if name in ("ISNULL", "CONTAINS", "STARTSWITH", "ENDSWITH", "ISDATE"):
            return "boolean"
        if name in ("DATE", "MAKEDATE", "TODAY"):
            return "date"
        if name in ("NOW", "DATETIME", "MAKEDATETIME"):
            return "datetime"
        if name in ("DATEADD", "DATETRUNC"):
            return self.dtype(args[-1] if name == "DATEADD" else args[1])
        if name == "IIF":
            return self._first(args[1:])
        if name in ("IFNULL", "ZN", "MIN", "MAX", "ATTR", "SUM", "ABS", "LOOKUP", "TOTAL",
                    "WINDOW_SUM", "WINDOW_MIN", "WINDOW_MAX", "RUNNING_SUM", "RUNNING_MIN",
                    "RUNNING_MAX"):
            return self._first(args)
        return "real"


class Translator:
    """Translate one expression.

    mode "column"   a calculated column; parameters are frozen at their default
    mode "measure"  a measure; parameters follow the slicer
    addressing      [(label column, sort column or None)] a table calculation runs along
    unhide          columns whose hidden members still count in table calculations
    """

    def __init__(self, model, mode, addressing=None, unhide=()):
        self.m, self.mode = model, mode
        self.addressing = addressing
        self.unhide = set(unhide)
        self.issues = []
        self.counter = 0

    def note(self, level, text):
        issue = Issue(level, text)
        if issue not in self.issues:
            self.issues.append(issue)

    def top(self, node):
        """Translate a whole field."""
        return self.value(node, "row" if self.mode == "column" else "agg")

    # -- values -----------------------------------------------------------

    def value(self, node, ctx):
        """DAX for the value of node. ctx is "row" or "agg"."""
        kind = node[0]
        if kind == "num":
            return node[1]
        if kind == "str":
            return quote_str(node[1])
        if kind == "date":
            return date_literal(node[1])
        if kind == "bool":
            return "TRUE()" if node[1] else "FALSE()"
        if kind == "null":
            return BLANK
        if kind == "param":
            return self.param(node[1])
        if kind == "field":
            return self.field(node, ctx)
        if self.m.dtype(node) == "boolean" and (kind in ("bin", "in", "un") or
                (kind == "call" and node[1] in ("ISNULL", "CONTAINS", "STARTSWITH", "ENDSWITH"))):
            yes, no = self.true(node, ctx), self.false(node, ctx)
            if not self.nullable(node):
                return f"({yes})"
            return f"IF({yes}, TRUE(), IF({no}, FALSE()))"
        if kind == "un":
            return f"-({self.value(node[2], ctx)})"
        if kind == "bin":
            return self.arith(node, ctx)
        if kind == "if":
            return self.switch([(self.true(c, ctx), v) for c, v in node[1]], node[2], ctx)
        if kind == "case":
            arms = [(self.true(("bin", "=", node[1], match), ctx), v) for match, v in node[2]]
            return self.switch(arms, node[3], ctx)
        if kind == "lod":
            return self.lod(node, ctx)
        if kind == "call":
            return self.call(node[1], node[2], ctx)
        raise Unsupported(kind)

    def param(self, name):
        p = self.m.parameters.get(name)
        if p is None:
            raise Unsupported(f"parameter {name} is not defined in the workbook")
        if self.mode == "column":
            self.note("review", f"Fixed at the current value of parameter \"{p.caption}\". "
                                "It will not follow the slicer.")
            return literal(p.value, p.dtype)
        return f"[{self.m.param_measure(name)}]"

    def field(self, node, ctx):
        name = node[1]
        f = self.m.field(name)
        if ctx == "agg":
            if self.m.level(node) == "row":
                if name in self.m.ast and not self._row_refs(self.m.ast[name]):
                    return self.value(self.m.ast[name], ctx)
                raise Unsupported(f"row-level field {f.caption} used outside an aggregate")
            return f"({self.value(self.m.ast[name], ctx)})"
        if self.m.level(node) != "row":
            raise Unsupported(f"aggregate field {f.caption} used at row level")
        if self.mode == "measure" and self.m.uses_param(node):
            if f.group_of:
                return self.group(f, ctx)
            return f"({self.value(self.m.ast[name], ctx)})"
        return self.m.cref(self.m.column_name(name))

    def group(self, f, ctx="row"):
        """A Tableau group: members mapped to a label, everything else kept."""
        source = ("field", f.group_of)
        col = self.value(source, ctx)
        src = self.m.field(f.group_of)
        arms = []
        for label, members in f.bins:
            keys = [BLANK if m == "%null%" else literal(m, src.dtype) for m in members]
            if keys:
                test = " || ".join(f"{col} == {k}" for k in keys)
                arms.append(f"{test}, {quote_str(label)}")
        other = col if src.dtype == "string" else f'{col} & ""'
        return f"SWITCH(TRUE(), {', '.join(arms)}, {other})" if arms else other

    def _row_refs(self, node):
        return any(n[0] in ("field", "lod") for n in F.walk(node))

    def switch(self, arms, other, ctx):
        tail = self.value(other, ctx) if other is not None else BLANK
        if len(arms) == 1:
            return f"IF({arms[0][0]}, {self.value(arms[0][1], ctx)}, {tail})"
        body = ", ".join(f"{t}, {self.value(v, ctx)}" for t, v in arms)
        return f"SWITCH(TRUE(), {body}, {tail})"

    def nullable(self, node):
        kind = node[0]
        if kind in ("num", "str", "date", "bool", "param"):
            return False
        if kind == "call":
            name, args = node[1], node[2]
            if name in ("COUNT", "COUNTD", "ZN", "ISNULL", "TODAY", "NOW", "PI", "INDEX", "SIZE"):
                return False
            if name == "DATE" and args and args[0][0] == "str":
                return False
            if name == "IFNULL":
                return self.nullable(args[1])
            if name in ("YEAR", "MONTH", "DAY", "LEFT", "RIGHT", "UPPER", "LOWER", "CONTAINS",
                        "ABS", "LEN", "STARTSWITH", "ENDSWITH"):
                return any(self.nullable(a) for a in args)
            return True
        if kind == "un":
            return self.nullable(node[2])
        if kind == "in":
            return self.nullable(node[1])
        if kind == "bin":
            return node[1] == "/" or self.nullable(node[2]) or self.nullable(node[3])
        if kind == "if":
            return node[2] is None or any(self.nullable(v) for _, v in node[1]) \
                or self.nullable(node[2])
        return True

    def guard(self, nodes, ctx, build, empty=BLANK):
        """build(*values), or empty when any nullable input is blank."""
        names, prefix, checks = [], [], []
        for n in nodes:
            text = self.value(n, ctx)
            if self.nullable(n):
                if len(text) > 60:
                    self.counter += 1
                    var = f"_v{self.counter}"
                    prefix.append(f"VAR {var} = {text}")
                    text = var
                checks.append(f"ISBLANK({text})")
            names.append(text)
        body = build(*names)
        if checks:
            if empty == "FALSE()":
                body = " && ".join(["NOT " + c for c in dict.fromkeys(checks)] + [body])
            else:
                body = f"IF({' || '.join(dict.fromkeys(checks))}, {empty}, {body})"
        if prefix:
            return f"({' '.join(prefix)} RETURN {body})"
        return f"({body})" if empty == "FALSE()" and checks else body

    def arith(self, node, ctx):
        op, a, b = node[1], node[2], node[3]
        ta, tb = self.m.dtype(a), self.m.dtype(b)
        if op == "+" and "string" in (ta, tb):
            return self.guard([a, b], ctx, lambda x, y: f"({x} & {y})")
        if op == "-" and ta in DATES and tb in DATES:
            return self.guard([a, b], ctx, lambda x, y: f"DATEDIFF({y}, {x}, DAY)")
        if op in "+-":
            return self.guard([a, b], ctx, lambda x, y: f"({x} {op} {y})")
        x, y = self.value(a, ctx), self.value(b, ctx)
        if op == "*":
            return f"({x} * {y})"
        if op == "/":
            return f"DIVIDE({x}, {y})"
        if op == "%":
            return self.guard([a, b], ctx, lambda p, q: f"({p} - {q} * TRUNC(DIVIDE({p}, {q})))")
        if op == "^":
            return self.guard([a, b], ctx, lambda p, q: f"POWER({p}, {q})")
        raise Unsupported(f"operator {op}")

    # -- conditions: "is true" and "is false" --------------------------------

    def true(self, node, ctx):
        return self.test(node, ctx, True)

    def false(self, node, ctx):
        return self.test(node, ctx, False)

    def test(self, node, ctx, want):
        kind = node[0]
        if kind == "bool":
            return "TRUE()" if node[1] is want else "FALSE()"
        if kind == "un" and node[1] == "NOT":
            return self.test(node[2], ctx, not want)
        if kind == "bin" and node[1] in ("AND", "OR"):
            joined = "&&" if (node[1] == "AND") is want else "||"
            return f"({self.test(node[2], ctx, want)} {joined} {self.test(node[3], ctx, want)})"
        if kind == "bin" and node[1] in INVERSE:
            if self.m.dtype(node[2]) == "boolean" and self.m.dtype(node[3]) == "boolean":
                return self.bool_compare(node, ctx, want)
            op = node[1] if want else INVERSE[node[1]]
            dax = {"=": "==", "<>": "<>"}.get(op, op)
            if op == "=" and not (self.nullable(node[2]) and self.nullable(node[3])):
                # Strict equality is already false when only one side can be blank.
                return f"({self.value(node[2], ctx)} == {self.value(node[3], ctx)})"
            return self.guard([node[2], node[3]], ctx, lambda x, y: f"{x} {dax} {y}", "FALSE()")
        if kind == "in":
            tests = [self.test(("bin", "=", node[1], item), ctx, want) for item in node[2]]
            return "(" + (" || " if want else " && ").join(tests) + ")"
        if kind == "call" and node[1] == "ISNULL":
            blank = f"ISBLANK({self.value(node[2][0], ctx)})"
            return blank if want else f"NOT {blank}"
        if kind == "call" and node[1] in ("CONTAINS", "STARTSWITH", "ENDSWITH"):
            def build(s, t):
                body = {"CONTAINS": f"CONTAINSSTRINGEXACT({s}, {t})",
                        "STARTSWITH": f"EXACT(LEFT({s}, LEN({t})), {t})",
                        "ENDSWITH": f"EXACT(RIGHT({s}, LEN({t})), {t})"}[node[1]]
                return body if want else f"NOT {body}"
            return self.guard(node[2], ctx, build, "FALSE()")
        if kind == "null":
            return "FALSE()"
        return f"({self.value(node, ctx)} == {'TRUE()' if want else 'FALSE()'})"

    def bool_compare(self, node, ctx, want):
        a, b = node[2], node[3]
        if node[1] not in ("=", "<>"):
            raise Unsupported("ordering comparison of true/false values")
        same = (node[1] == "=") is want
        ta, fa, tb, fb = self.true(a, ctx), self.false(a, ctx), self.true(b, ctx), self.false(b, ctx)
        if same:
            return f"(({ta} && {tb}) || ({fa} && {fb}))"
        return f"(({ta} && {fb}) || ({fa} && {tb}))"

    # -- functions -----------------------------------------------------------

    def call(self, name, args, ctx):
        if is_table_calc(name):
            if ctx != "agg":
                raise Unsupported(f"table calculation {name} at row level")
            return self.table_calc(name, args)
        if name in AGGS and not (name in ("MIN", "MAX") and len(args) == 2):
            if ctx == "row":
                raise Unsupported(f"{name} inside a row-level expression")
            return self.agg(name, args)
        simple = getattr(self, "fn_" + name.lower(), None)
        if simple is None:
            raise Unsupported(f"function {name}")
        return simple(args, ctx)

    def _text1(self, fn, args, ctx):
        return self.guard(args, ctx, lambda *v: f"{fn}({', '.join(v)})")

    def fn_left(self, a, c): return self._text1("LEFT", a, c)
    def fn_right(self, a, c): return self._text1("RIGHT", a, c)
    def fn_upper(self, a, c): return self._text1("UPPER", a, c)
    def fn_lower(self, a, c): return self._text1("LOWER", a, c)
    def fn_len(self, a, c): return self._text1("LEN", a, c)
    def fn_abs(self, a, c): return self._text1("ABS", a, c)
    def fn_sqrt(self, a, c): return self._text1("SQRT", a, c)
    def fn_exp(self, a, c): return self._text1("EXP", a, c)
    def fn_ln(self, a, c): return self._text1("LN", a, c)
    def fn_sign(self, a, c): return self._text1("SIGN", a, c)
    def fn_power(self, a, c): return self._text1("POWER", a, c)
    def fn_replace(self, a, c): return self._text1("SUBSTITUTE", a, c)
    def fn_year(self, a, c): return self._text1("YEAR", a, c)
    def fn_month(self, a, c): return self._text1("MONTH", a, c)
    def fn_day(self, a, c): return self._text1("DAY", a, c)
    def fn_quarter(self, a, c): return self._text1("QUARTER", a, c)
    def fn_makedate(self, a, c): return self._text1("DATE", a, c)
    def fn_pi(self, a, c): return "PI()"
    def fn_today(self, a, c): return self._clock("TODAY()")
    def fn_now(self, a, c): return self._clock("NOW()")

    def _clock(self, text):
        if self.mode == "column":
            self.note("info", "Uses the current date, which updates when the data is refreshed.")
        return text

    def fn_square(self, a, c):
        return self.guard(a, c, lambda x: f"POWER({x}, 2)")

    def fn_log(self, a, c):
        return self.guard(a, c, lambda x, b="10": f"LOG({x}, {b})")

    def fn_trim(self, a, c):
        self.note("review", "DAX TRIM also collapses repeated spaces inside the text.")
        return self._text1("TRIM", a, c)

    def fn_mid(self, a, c):
        return self.guard(a, c, lambda s, i, n="1000000": f"MID({s}, {i}, {n})")

    def fn_find(self, a, c):
        return self.guard(a, c, lambda s, t, i="1": f"FIND({t}, {s}, {i}, 0)")

    def fn_split(self, a, c):
        def build(s, d, n):
            index = int(re.sub(r"[()\s]", "", n))
            fn = "PATHITEM" if index > 0 else "PATHITEMREVERSE"
            pipe = "UNICHAR(57344)"
            path = f'SUBSTITUTE(SUBSTITUTE({s}, "|", {pipe}), {d}, "|")'
            return f'SUBSTITUTE({fn}({path}, {abs(index)}), {pipe}, "|")'
        if a[2][0] not in ("num", "un"):
            raise Unsupported("SPLIT with a computed position")
        return self.guard(a, c, build)

    def fn_round(self, a, c):
        return self.guard(a, c, lambda x, n="0": f"ROUND({x}, {n})")

    def fn_floor(self, a, c):
        return self.guard(a, c, lambda x: f"INT({x})")

    def fn_ceiling(self, a, c):
        return self.guard(a, c, lambda x: f"-INT(-({x}))")

    def fn_int(self, a, c):
        return self._number(a[0], c, lambda x: f"TRUNC({x})")

    def fn_float(self, a, c):
        return self._number(a[0], c, lambda x: x)

    def _number(self, node, c, build):
        kind = self.m.dtype(node)
        if kind == "boolean":
            return f"IF({self.true(node, c)}, 1, IF({self.false(node, c)}, 0))"
        if kind == "string":
            return self.guard([node], c, lambda x: f"IFERROR({build(f'VALUE({x})')}, {BLANK})")
        if kind in DATES:
            raise Unsupported("converting a date to a number")
        return self.guard([node], c, build)

    def fn_str(self, a, c):
        kind = self.m.dtype(a[0])
        if kind == "string":
            return self.value(a[0], c)
        if kind == "boolean":
            return f'IF({self.true(a[0], c)}, "true", IF({self.false(a[0], c)}, "false"))'
        if kind in DATES:
            return self.guard(a, c, lambda x: f'FORMAT({x}, "yyyy-mm-dd")')
        return self.guard(a, c, lambda x: f'({x} & "")')

    def fn_date(self, a, c):
        node = a[0]
        if node[0] == "str":
            return date_literal(node[1])
        kind = self.m.dtype(node)
        if kind == "string":
            return self.guard(a, c, lambda x: f"IFERROR(DATEVALUE({x}), {BLANK})")
        if kind == "date":
            return self.value(node, c)
        return self.guard(a, c, lambda x: f"DATE(YEAR({x}), MONTH({x}), DAY({x}))")

    def fn_zn(self, a, c): return f"COALESCE({self.value(a[0], c)}, 0)"

    def fn_ifnull(self, a, c):
        return f"COALESCE({self.value(a[0], c)}, {self.value(a[1], c)})"

    def fn_iif(self, a, c):
        yes, no = self.value(a[1], c), self.value(a[2], c)
        unknown = self.value(a[3], c) if len(a) > 3 else BLANK
        if not self.nullable(a[0]):
            return f"IF({self.true(a[0], c)}, {yes}, {no})"
        return f"IF({self.true(a[0], c)}, {yes}, IF({self.false(a[0], c)}, {no}, {unknown}))"

    def fn_min(self, a, c): return self._text1("MIN", a, c)
    def fn_max(self, a, c): return self._text1("MAX", a, c)

    @staticmethod
    def _part(node):
        if node[0] != "str":
            raise Unsupported("computed date part")
        return node[1].lower()

    def _week_start(self, args, at):
        if len(args) > at:
            return WEEKDAYS.index(self._part(args[at]))
        self.note("info", "Weeks are assumed to start on Sunday.")
        return 0

    def fn_datepart(self, a, c):
        part = self._part(a[0])
        if part in ("year", "month", "day", "quarter", "hour", "minute", "second"):
            return self._text1(part.upper(), [a[1]], c)
        if part == "weekday":
            start = self._week_start(a, 2)
            if start == 0:
                return self.guard([a[1]], c, lambda x: f"WEEKDAY({x}, 1)")
            return self.guard([a[1]], c, lambda x: f"MOD(WEEKDAY({x}, 1) - {start + 1}, 7) + 1")
        if part == "week":
            start = self._week_start(a, 2)
            code = [1, 2, 12, 13, 14, 15, 16][start]
            return self.guard([a[1]], c, lambda x: f"WEEKNUM({x}, {code})")
        if part == "iso-week":
            return self.guard([a[1]], c, lambda x: f"WEEKNUM({x}, 21)")
        if part == "dayofyear":
            return self.guard([a[1]], c, lambda x: f"DATEDIFF(DATE(YEAR({x}), 1, 1), {x}, DAY) + 1")
        raise Unsupported(f"date part {part}")

    def fn_week(self, a, c): return self.fn_datepart([("str", "week"), *a], c)

    def fn_datename(self, a, c):
        part = self._part(a[0])
        names = {"month": "mmmm", "weekday": "dddd"}
        if part in names:
            return self.guard([a[1]], c, lambda x: f'FORMAT({x}, "{names[part]}")')
        inner = self.fn_datepart(a, c)
        return self.guard([a[1]], c, lambda x: f'(({inner}) & "")')

    def trunc(self, part, x, start=0):
        if part == "day":
            return f"DATE(YEAR({x}), MONTH({x}), DAY({x}))"
        if part == "month":
            return f"DATE(YEAR({x}), MONTH({x}), 1)"
        if part == "quarter":
            return f"DATE(YEAR({x}), 3 * QUARTER({x}) - 2, 1)"
        if part == "year":
            return f"DATE(YEAR({x}), 1, 1)"
        if part == "week":
            return f"(DATE(YEAR({x}), MONTH({x}), DAY({x})) - MOD(WEEKDAY({x}, 1) - {start + 1}, 7))"
        raise Unsupported(f"date part {part}")

    def fn_datetrunc(self, a, c):
        part = self._part(a[0])
        start = self._week_start(a, 2) if part == "week" else 0
        return self.guard([a[1]], c, lambda x: self.trunc(part, x, start))

    def fn_datediff(self, a, c):
        part = self._part(a[0])
        if part == "week":
            start = self._week_start(a, 3)
            return self.guard(a[1:3], c, lambda x, y: "DIVIDE(DATEDIFF("
                              f"{self.trunc('week', x, start)}, {self.trunc('week', y, start)}, DAY), 7)")
        if part not in ("day", "month", "quarter", "year", "hour", "minute", "second"):
            raise Unsupported(f"date part {part}")
        return self.guard(a[1:3], c, lambda x, y: f"DATEDIFF({x}, {y}, {part.upper()})")

    def fn_dateadd(self, a, c):
        part = self._part(a[0])
        months = {"month": 1, "quarter": 3, "year": 12}
        days = {"day": "1", "weekday": "1", "week": "7"}
        if part in months:
            return self.guard(a[1:3], c, lambda n, x: f"EDATE({x}, {months[part]} * ({n}))")
        if part in days:
            return self.guard(a[1:3], c, lambda n, x: f"({x} + {days[part]} * ({n}))")
        raise Unsupported(f"DATEADD by {part}")

    # -- aggregates -------------------------------------------------------------

    def lod_dims(self, node, seen=()):
        """Dimensions of a field that is only a FIXED expression, else None."""
        if node[0] == "lod" and node[1] == "FIXED":
            return node[2]
        if node[0] == "field" and node[1] in self.m.ast and node[1] not in seen:
            return self.lod_dims(self.m.ast[node[1]], (*seen, node[1]))
        return None

    def mixes_lod(self, node, seen=()):
        """Whether a level-of-detail expression appears anywhere below node."""
        for n in F.walk(node):
            if n[0] == "lod":
                return True
            if n[0] == "field" and n[1] in self.m.ast and n[1] not in seen:
                if self.mixes_lod(self.m.ast[n[1]], (*seen, n[1])):
                    return True
        return False

    def agg(self, name, args):
        node, t = args[0], self.m.tref()
        if node[0] == "field" and node[1].startswith(ROW_COUNT):
            if name != "COUNT":
                raise Unsupported(f"{name} of a whole table")
            return f"COUNTROWS({t})"
        if self.m.level(node) != "row":
            raise Unsupported("aggregate of an aggregate")
        if node[0] == "lod" and node[1] == "INCLUDE":
            dims = [self.dim(d) for d in node[2]]
            inner = Translator(self.m, "measure").merge_into(self)
            body = inner.value(node[3], "agg")
            return f"{self._iter(name)}(SUMMARIZE({t}, {', '.join(dims)}), CALCULATE({body}))"
        if node[0] == "lod" and node[1] == "EXCLUDE":
            dims = [self.dim(d) for d in node[2]]
            self.note("review", "EXCLUDE is reproduced with ALLSELECTED. Check it on each visual.")
            body = self.value(node[3], "agg")
            return f"CALCULATE({body}, ALLSELECTED({', '.join(dims)}))"
        if self.m.dtype(node) == "boolean" and name in ("MIN", "MAX"):
            body = f"IF({self.true(node, 'row')}, 1, IF({self.false(node, 'row')}, 0))"
            self.counter += 1
            v = f"_v{self.counter}"
            return f"(VAR {v} = {name}X({t}, {body}) RETURN IF(NOT ISBLANK({v}), {v} == 1))"
        dims = self.lod_dims(node)
        if name in REPEAT_SENSITIVE:
            if dims is not None:
                return self.distinct_groups(name, args, dims)
            if self.mixes_lod(node):
                self.note("review", f"{name} over a formula that combines level-of-detail values "
                                    "is calculated once per source row.")
        text = self.value(node, "row")
        plain = node[0] == "field" and text.startswith(t + "[")
        if name == "ATTR":
            low = f"MIN({text})" if plain else f"MINX({t}, {text})"
            high = f"MAX({text})" if plain else f"MAXX({t}, {text})"
            star = ', "*"' if self.m.dtype(node) == "string" else ""
            return f"IF({low} == {high}, {low}{star})"
        if name == "PERCENTILE":
            return f"PERCENTILEX.INC({t}, {text}, {self.value(args[1], 'agg')})"
        if plain:
            count = f"{COLUMN_AGG[name]}({text})"
        elif name == "COUNTD":
            count = f'COUNTROWS(FILTER(DISTINCT(SELECTCOLUMNS({t}, "v", {text})), NOT ISBLANK([v])))'
        else:
            count = f"{ITER_AGG[name]}({t}, {text})"
        return count

    @staticmethod
    def _iter(name):
        if name not in ITER_AGG:
            raise Unsupported(f"{name} of a level-of-detail expression")
        return ITER_AGG[name]

    def merge_into(self, parent):
        self.issues = parent.issues
        self.counter = parent.counter + 100
        return self

    def distinct_groups(self, name, args, dims):
        node, t = args[0], self.m.tref()
        cols = [self.dim(d) for d in dims]
        if self.mode == "measure" and self.m.uses_param(node):
            self.note("review", "A level-of-detail expression that depends on a parameter is "
                                "calculated once per source row.")
            value = self.value(node, "row")
            return f"{self._iter(name)}({t}, {value})"
        if node[0] == "lod":
            col = self.helper(node)
        else:
            col = self.value(node, "row")
        groups = f"SUMMARIZE({t}, {', '.join(dict.fromkeys([*cols, col]))})"
        if name == "PERCENTILE":
            return f"PERCENTILEX.INC({groups}, {col}, {self.value(args[1], 'agg')})"
        return f"{self._iter(name)}({groups}, {col})"

    # -- level of detail ----------------------------------------------------------

    def helper(self, node):
        """A hidden calculated column holding a row-level expression."""
        for column, known in self.m.helpers.items():
            if known == node:
                return self.m.cref(column)
        column = f"_calc {len(self.m.helpers) + 1}"
        self.m.helpers[column] = node
        return self.m.cref(column)

    def dim(self, node):
        if node[0] == "field":
            if self.m.level(node) != "row":
                raise Unsupported("aggregate used as a level-of-detail dimension")
            self.m.field(node[1])
            if self.m.uses_param(node):
                self.note("review", "A dimension of a level-of-detail expression depends on a "
                                    "parameter and is fixed at its current value.")
            return self.m.cref(self.m.column_name(node[1]))
        return self.helper(node)

    def lod(self, node, ctx):
        kind, dims, body = node[1], node[2], node[3]
        if kind != "FIXED":
            raise Unsupported(f"{kind} expression outside an aggregate")
        cols = [self.dim(d) for d in dims]
        t = self.m.tref()
        keep = f"ALLEXCEPT({t}, {', '.join(cols)})" if cols else f"REMOVEFILTERS({t})"
        inner = self.value(body, "agg")
        kept = f", {self.m.cref(self.m.kept)} = TRUE()" if self.m.kept else ""
        return f"CALCULATE({inner}, {keep}{kept})"

    # -- table calculations ----------------------------------------------------------

    def along(self):
        """Every column the calculation runs along, sort keys included."""
        if not self.addressing:
            raise Unsupported("table calculation with no dimension to run along")
        return [c for pair in self.addressing for c in pair if c]

    def lift(self):
        """Filter arguments that widen the context to all marks along the calculation."""
        cols = self.along()
        shown = [c for c in cols if c not in self.unhide]
        hidden = [c for c in cols if c in self.unhide]
        return ", ".join(([f"ALLSELECTED({', '.join(shown)})"] if shown else [])
                         + ([f"REMOVEFILTERS({', '.join(hidden)})"] if hidden else []))

    def marks(self):
        """The marks a table calculation runs over, after filters."""
        return (f"CALCULATETABLE(SUMMARIZE({self.m.tref()}, {', '.join(self.along())}), "
                f"{self.lift()})")

    def order(self):
        self.along()
        return "ORDERBY(" + ", ".join(f"{sort or label}, ASC"
                                      for label, sort in self.addressing) + ")"

    def window(self, start, end):
        """Marks between two positions; each is (number, ABS or REL)."""
        return (f"WINDOW({start[0]}, {start[1]}, {end[0]}, {end[1]}, {self.marks()}, "
                f"{self.order()})")

    @staticmethod
    def position(node):
        """A window bound: an offset from this mark, FIRST() or LAST()."""
        if node[0] == "num" and node[1].isdigit():
            return int(node[1]), "REL"
        if node[0] == "un" and node[2][0] == "num" and node[2][1].isdigit():
            return -int(node[2][1]), "REL"
        if node == ("call", "FIRST", []):
            return 1, "ABS"
        if node == ("call", "LAST", []):
            return -1, "ABS"
        raise Unsupported("computed window position")

    def table_calc(self, name, args):
        so_far = lambda: self.window((1, "ABS"), (0, "REL"))
        if name == "INDEX":
            return f"COUNTROWS({so_far()})"
        if name == "FIRST":
            return f"(1 - COUNTROWS({so_far()}))"
        if name == "LAST":
            return f"(COUNTROWS({self.marks()}) - COUNTROWS({so_far()}))"
        if name == "SIZE":
            return f"COUNTROWS({self.marks()})"
        if not args:
            raise Unsupported(f"table calculation {name}")
        body = self.value(args[0], "agg")
        if name == "TOTAL":
            return f"CALCULATE({body}, {self.lift()})"
        if name in ("RANK", "RANK_DENSE"):
            order = "ASC" if len(args) > 1 and args[1] == ("str", "asc") else "DESC"
            ties = "DENSE" if name == "RANK_DENSE" else "SKIP"
            return (f"IF(NOT ISBLANK({body}), RANKX({self.marks()}, CALCULATE({body}), , "
                    f"{order}, {ties}))")
        if name.startswith("RUNNING_"):
            return f"{self._iter(name[8:])}({so_far()}, CALCULATE({body}))"
        if name == "LOOKUP":
            return self.lookup(body, self.position(args[1]) if len(args) > 1 else (0, "REL"))
        if name in ("WINDOW_COVAR", "WINDOW_COVARP"):
            if len(args) != 2:
                raise Unsupported(f"{name} with a limited window")
            return self.covariance(self.marks(), body, self.value(args[1], "agg"),
                                   name == "WINDOW_COVAR")
        if name.startswith("WINDOW_") and len(args) in (1, 3):
            marks = self.marks() if len(args) == 1 else \
                self.window(self.position(args[1]), self.position(args[2]))
            return f"{self._iter(name[7:])}({marks}, CALCULATE({body}))"
        raise Unsupported(f"table calculation {name}")

    def covariance(self, marks, x, y, sample):
        self.counter += 1
        n = self.counter
        rows = (f'FILTER(ADDCOLUMNS({marks}, "@x", CALCULATE({x}), "@y", CALCULATE({y})), '
                "NOT ISBLANK([@x]) && NOT ISBLANK([@y]))")
        count = f"COUNTROWS(_r{n})" + (" - 1" if sample else "")
        return (f"(VAR _r{n} = {rows} VAR _mx{n} = AVERAGEX(_r{n}, [@x]) "
                f"VAR _my{n} = AVERAGEX(_r{n}, [@y]) RETURN "
                f"DIVIDE(SUMX(_r{n}, ([@x] - _mx{n}) * ([@y] - _my{n})), {count}))")

    def lookup(self, body, place):
        number, kind = place
        if kind == "ABS":
            return f"CALCULATE({body}, INDEX({number}, {self.marks()}, {self.order()}))"
        if number == 0:
            return body
        return f"CALCULATE({body}, OFFSET({number}, {self.marks()}, {self.order()}))"

    def quick(self, calc, base):
        """A quick table calculation applied to the aggregate DAX in base."""
        if calc.kind == "PctTotal":
            return f"DIVIDE({base}, CALCULATE({base}, {self.lift()}))"
        if calc.kind in ("Difference", "PctDiff"):
            before = self.lookup(base, (calc.offset or -1, "REL"))
            change = "_now - _before" if calc.kind == "Difference" \
                else "DIVIDE(_now - _before, ABS(_before))"
            return (f"(VAR _now = {base} VAR _before = {before} RETURN "
                    f"IF(NOT ISBLANK(_now) && NOT ISBLANK(_before), {change}))")
        if calc.kind == "CumTotal":
            return f"SUMX({self.window((1, 'ABS'), (0, 'REL'))}, CALCULATE({base}))"
        if calc.kind == "Rank":
            return (f"IF(NOT ISBLANK({base}), RANKX({self.marks()}, CALCULATE({base}), , "
                    "DESC, SKIP))")
        raise Unsupported(f"quick table calculation {calc.kind}")
