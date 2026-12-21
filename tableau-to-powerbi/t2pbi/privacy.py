"""Find fields that hold personal data and remove their real values.

A workbook file carries real values even without its data: filter selections,
groups, aliases, sort orders, parameter lists and IDs typed into formulas. Every
one of those attached to a personal field is replaced with a made-up value before
anything is written.
"""
import re

from . import formula as F
from . import reader

PEOPLE = r"(student|stu|pupil|teacher|staff|employee|emp|offender|victim|guardian|parent|mother|" \
         r"father|counselor|principal|administrator|homeroom|author|written|entered|referred|" \
         r"submitted|created|assigned|person|contact|user)"
RULES = [
    ("email", r"e_?mail"),
    ("phone", r"phone|mobile|\bcell\b|fax"),
    ("birth", r"birth|\bdob\b"),
    ("place", r"address|street|\bapt\b|\bzip|postal|latitude|longitude|\blat\b|\blon\b|\blng\b|"
              r"geocod|\bcoord|house_?n|(stu|student|home)_?(lat|lon|lng|x|y)$"),
    ("id", rf"{PEOPLE}.*(id|ids|number|num|no|code|key|#)$|{PEOPLE}s?_?id\b|nyssis|osis|\bssn\b|"
           r"social_?security|badge|local_?id|state_?id|(incident|referral|case|ticket).*id$"),
    ("first", r"(first|given|preferred|middle)_?(name|initial)|^f_?name$"),
    ("last", r"(last|sur|family)_?name|^l_?name$"),
    ("name", rf"{PEOPLE}s?_?(full_?)?(name|by|names)?$|{PEOPLE}.*name|full_?name|(written|entered|"
             r"referred|submitted|created)_?by"),
    ("name", PEOPLE + r"(?!.*(type|status|gender|sex|race|ethnic\w*|grade|level|category|group|flag|"
             r"year|rate|forces|military|absen\w*|present|attend\w*|score|title|count|day|days|show)$)"),
]
NOT_PERSONAL = re.compile(r"^(#|%|num|number_of|count|total|school|sch_)|counts?$|course_?name", re.I)

FIRST = ["Avery", "Blake", "Casey", "Drew", "Emery", "Finley", "Gray", "Harper", "Indigo", "Jules",
         "Kai", "Logan", "Morgan", "Noel", "Oakley", "Parker", "Quinn", "Reese", "Sage", "Tatum"]
LAST = ["Alder", "Birch", "Cedar", "Dale", "Elm", "Fielding", "Grove", "Hollow", "Ivywood",
        "Juniper", "Knoll", "Larch", "Meadows", "Northfield", "Oakhurst", "Pinewood", "Quarry",
        "Ridge", "Stonebrook", "Thornton", "Underhill", "Valewood", "Willowby", "Yarrow"]


def _snake(text):
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text.strip("[]"))
    return re.sub(r"[\s.\-]+", "_", text).strip("_").lower()


def classify(*names):
    """The kind of personal data a field name suggests, or None."""
    for text in names:
        text = _snake(text or "")
        if NOT_PERSONAL.search(text):
            continue
        for kind, pattern in RULES:
            if re.search(pattern.replace(r"\b", r"(?:\b|(?<=_)|(?=_))"), text):
                return kind
    return None


def person(index, offset=0):
    """A stable made-up (first, last) pair."""
    index += offset
    return FIRST[index % len(FIRST)], LAST[(index // len(FIRST) + index * 7) % len(LAST)]


def fake(kind, index, dtype="string", offset=0):
    """A made-up value of a kind. IDs start at 900001 so they are easy to recognise."""
    first, last = person(index, offset)
    number = 900001 + offset + index
    if dtype in ("integer", "real"):
        return number if kind != "place" else round(40 + (index % 97) / 1000, 4)
    if kind == "first":
        return first
    if kind == "last":
        return last
    if kind == "email":
        return f"{first}.{last}{index}@example.org".lower()
    if kind == "phone":
        return f"555-01{index % 100:02d}"
    if kind == "place":
        return f"{100 + index} Example Street"
    if kind == "id":
        return str(number)
    return f"{last}, {first} {index + 1}"


class Scrubber:
    """Replace real personal values throughout a workbook, consistently."""

    def __init__(self, workbook, extra=()):
        self.wb = workbook
        self.extra = {e.strip("[]").lower() for e in extra}
        self.kinds = {}             # (datasource, field) -> kind
        self.param_kinds = {}
        self.param_fields = {}      # parameter -> (datasource, personal field it is compared with)
        self.map = {}               # (kind, real) -> made-up
        self.real = set()           # originals, kept in memory for the leak check only
        self.notes = []
        self.trees = {}

    def run(self):
        self._parse()
        self._classify()
        for ds in self.wb.datasources.values():
            self._fields(ds)
            self._keyed(ds.name, ds.sorts, ds.colors)
        self._parameters()
        for ws in self.wb.worksheets:
            self._worksheet(ws)
        for ds in self.wb.datasources.values():
            for f in ds.filters + ds.shared:
                self._filter(ds.name, f)
        return self

    def _parse(self):
        for ds in self.wb.datasources.values():
            for f in ds.fields.values():
                if f.formula:
                    try:
                        self.trees[(ds.name, f.name)] = F.parse(f.formula)
                    except F.FormulaError:
                        pass
        for dsn, f in self._filters():
            for text in (f.condition, f.top and f.top[2]):
                try:
                    if text:
                        self.trees[(dsn, id(f))] = F.parse(text)
                except F.FormulaError:
                    pass

    def _filters(self):
        """(data source, filter) for every filter, whatever level it sits at."""
        for ds in self.wb.datasources.values():
            for f in ds.filters + ds.shared:
                yield ds.name, f
        for ws in self.wb.worksheets:
            for f in ws.filters:
                yield f.ds, f

    def _classify(self):
        for ds in self.wb.datasources.values():
            for f in ds.fields.values():
                # A calculated field is judged by what it shows, not by its name.
                kind = None if (ds.name, f.name) in self.trees or f.group_of \
                    else classify(f.name, f.caption)
                if f.caption.lower() in self.extra or f.name.strip("[]").lower() in self.extra:
                    kind = kind or "name"
                if kind and f.dtype != "boolean" and not f.unsupported:
                    self.kinds[(ds.name, f.name)] = kind
            changed = True
            while changed:
                changed = False
                for f in ds.fields.values():
                    if (ds.name, f.name) in self.kinds or f.dtype == "boolean":
                        continue
                    kind = self._inherits(ds.name, f)
                    if kind:
                        self.kinds[(ds.name, f.name)] = kind
                        changed = True
        for p in self.wb.parameters.values():
            kind = classify(p.caption)
            if kind or p.caption.lower() in self.extra:
                self.param_kinds[p.name] = kind or "name"
        for (dsn, _), tree in self.trees.items():
            for node in F.walk(tree):
                if node[0] == "bin" and node[1] in ("=", "<>", "+"):
                    kind = self._kind_in(dsn, node)
                    if kind:
                        for n in F.walk(node):
                            name = n[1] if n[0] in ("param", "field") else None
                            if name in self.wb.parameters:
                                self.param_kinds.setdefault(name, kind)
                                self.param_fields.setdefault(name, next(
                                    ((dsn, x[1]) for x in F.walk(node) if x[0] == "field"
                                     and (dsn, x[1]) in self.kinds), None))

    def _inherits(self, dsn, f):
        """A text field that shows a personal field is personal too."""
        if f.group_of:
            return None             # group labels are categories; members are replaced below
        tree = self.trees.get((dsn, f.name))
        if tree is None or f.dtype != "string":
            return None
        return self._shown_kind(dsn, tree)

    def _shown_kind(self, dsn, node):
        """Kind of personal data in the value of a node, ignoring conditions."""
        kind = node[0]
        if kind == "field":
            return self.kinds.get((dsn, node[1]))
        if kind == "if":
            nodes = [v for _, v in node[1]] + ([node[2]] if node[2] else [])
        elif kind == "case":
            nodes = [v for _, v in node[2]] + ([node[3]] if node[3] else [])
        elif kind == "lod":
            nodes = [node[3]]
        elif kind == "call" and node[1] in ("COUNT", "COUNTD", "ISNULL", "LEN", "CONTAINS"):
            nodes = []
        else:
            nodes = F.children(node)
        return next((k for k in (self._shown_kind(dsn, n) for n in nodes) if k), None)

    def _kind_in(self, dsn, node):
        return next((self.kinds[(dsn, n[1])] for n in F.walk(node)
                     if n[0] == "field" and (dsn, n[1]) in self.kinds), None)

    def swap(self, kind, value):
        """The made-up stand-in for a real value."""
        if value in ("%null%", "", None) or value in ("%all%", "All"):
            return value
        key = (kind, value)
        if key not in self.map:
            numeric = bool(re.fullmatch(r"-?\d+(\.0)?", value)) and kind == "id"
            made = fake(kind, len(self.map), "integer" if numeric else "string", 5000)
            self.map[key] = str(made)
            if len(value) >= 4:
                self.real.add(value)
        return self.map[key]

    def _fields(self, ds):
        for f in ds.fields.values():
            kind = self.kinds.get((ds.name, f.name))
            if kind and f.aliases:
                f.aliases = {self.swap(kind, k): self.swap(kind, v) for k, v in f.aliases.items()}
            if f.group_of and f.bins:
                source = self.kinds.get((ds.name, f.group_of))
                if source:
                    f.bins = [(label, [self.swap(source, m) for m in members])
                              for label, members in f.bins]
            tree = self.trees.get((ds.name, f.name))
            if tree is not None:
                clean = self._tree(ds.name, f, tree)
                if clean != tree:
                    f.ast = clean

    def _tree(self, dsn, f, node):
        compares = (node[0] == "bin" and node[1] in ("=", "<>", "<", ">", "<=", ">=")) \
            or node[0] == "in" or (node[0] == "call" and node[1] in ("CONTAINS", "STARTSWITH",
                                                                     "ENDSWITH", "FIND"))
        if compares:
            kind = self._kind_in(dsn, node)
            if kind:
                return self._literals(kind, node)
        if node[0] == "case":
            kind = self._kind_in(dsn, node[1])
            if kind:
                node = ("case", node[1], [(self._literals(kind, m), v) for m, v in node[2]], node[3])
        if node[0] == "if":
            for cond, value in node[1]:
                if value[0] == "str" and self._kind_in(dsn, cond) and \
                        re.fullmatch(r"[A-Z][a-z'-]+,? [A-Z][a-z'-]+", value[1]):
                    self.notes.append(f"Formula of \"{f.caption}\" returns fixed text for specific "
                                      "people. Check that it holds no real name.")
        return F.rebuild(node, lambda n: self._tree(dsn, f, n))

    def _literals(self, kind, node):
        if node[0] == "str" or (node[0] == "num" and len(node[1]) >= 4):
            return (node[0], self.swap(kind, node[1]))
        return F.rebuild(node, lambda n: self._literals(kind, n))

    def _parameters(self):
        for name, kind in self.param_kinds.items():
            p = self.wb.parameters[name]

            def clean(v):
                bare = v[1:-1] if v and len(v) > 1 and v[0] == v[-1] == '"' else v
                made = self.swap(kind, bare)
                return f'"{made}"' if p.dtype == "string" and made else made
            if p.dtype in ("string", "integer"):
                p.value = clean(p.value)
                p.members = [clean(m) for m in p.members]

    def _instance_kind(self, dsn, name, ws=None):
        if ws is not None and (dsn, name) in ws.instances:
            name = ws.instances[(dsn, name)].column
        else:
            m = re.match(r"\[\w+:(.*):\w+(?::\d+)?\]$", name)
            name = f"[{m[1]}]" if m else name
        return self.kinds.get((dsn, name))

    def _keyed(self, dsn, sorts, colors, ws=None):
        for key in list(sorts):
            kind = self._instance_kind(dsn, key, ws)
            if kind:
                sorts[key] = [self.swap(kind, m) for m in sorts[key]]
        for key in list(colors):
            kind = self._instance_kind(dsn, key, ws)
            if kind:
                colors[key] = {self.swap(kind, m): c for m, c in colors[key].items()}

    def _filter(self, dsn, f, ws=None):
        kind = self._instance_kind(dsn, f.instance, ws)
        if kind:
            f.members = [self.swap(kind, m) for m in f.members]
            f.low, f.high = self.swap(kind, f.low), self.swap(kind, f.high)
        tree = self.trees.get((dsn, id(f)))
        if tree is not None:
            f.tree = self._tree(dsn, reader.Field("", f"filter on {f.instance}"), tree)

    def _worksheet(self, ws):
        for f in ws.filters:
            self._filter(f.ds, f, ws)
        for table in (ws.sorts, ws.colors):
            for ref in list(table):
                kind = self._instance_kind(*ref, ws)
                if kind and isinstance(table[ref], dict):
                    table[ref] = {self.swap(kind, m): c for m, c in table[ref].items()}
                elif kind:
                    table[ref] = [self.swap(kind, m) for m in table[ref]]


def find_leaks(folder, real):
    """Files under folder that contain a real personal value. Values are not returned."""
    if not real:
        return []
    pattern = re.compile(r"(?<![\w])(?:" + "|".join(
        re.escape(v) for v in sorted(real, key=len, reverse=True)) + r")(?![\w])")
    return [str(p.relative_to(folder)) for p in sorted(folder.rglob("*"))
            if p.is_file() and pattern.search(p.read_text("utf-8", "ignore"))]
