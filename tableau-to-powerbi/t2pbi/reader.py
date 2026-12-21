"""Read the structure of a Tableau workbook (.twb or .twbx).

Only the workbook XML is read. Rows in packaged extracts, spreadsheets and CSV
files are never opened, so no source record can reach the output.
"""
import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

REF = re.compile(r"\[((?:[^\]]|\]\])+)\]\.((?:\[__tableau_internal_object_id__\]\.)?"
                 r"\[(?:[^\]]|\]\])*\])")
TYPES = {"string", "integer", "real", "boolean", "date", "datetime"}


@dataclass
class Field:
    name: str                       # internal name, with brackets
    caption: str
    dtype: str = "string"
    role: str = "dimension"
    formula: str = None             # calculated field
    group_of: str = None            # source field of a Tableau group
    bins: list = None               # [(label, [members])]
    bin_size: str = None            # numeric bins, not converted
    unsupported: str = None
    aliases: dict = field(default_factory=dict)     # member -> label shown
    fmt: str = None                                 # Tableau number format
    ast: tuple = None                               # set when a formula had to be rewritten


@dataclass
class Parameter:
    name: str
    caption: str
    dtype: str
    value: str                      # Tableau literal, e.g. "\"All\"" or #2024-01-01#
    domain: str
    members: list
    low: str = None
    high: str = None
    step: str = None


@dataclass
class DataSource:
    name: str
    caption: str
    fields: dict = field(default_factory=dict)
    connections: list = field(default_factory=list)
    table_count: int = 1
    colors: dict = field(default_factory=dict)      # instance name -> {member: hex}
    sorts: dict = field(default_factory=dict)       # instance or field name -> [members]


@dataclass
class TableCalc:
    kind: str                       # PctTotal, Difference, ... or None for a formula
    ordering: str
    order_fields: list
    offset: int = None


@dataclass
class Instance:
    """A field as used on a worksheet: the field, its aggregation, its table calculation."""
    ds: str
    name: str
    column: str
    derivation: str
    calc: TableCalc = None
    calc_count: int = 0


@dataclass
class Filter:
    ds: str
    instance: str
    kind: str
    members: list
    exclude: bool
    low: str = None
    high: str = None
    hide: bool = False              # Tableau "Hide": removed from view, kept in table calculations
    context: bool = False
    everything: bool = False        # a range control left at "all values"


@dataclass
class Worksheet:
    name: str
    title: str
    marks: list
    rows: list
    cols: list
    encodings: list                 # [(channel, (ds, instance))]
    instances: dict
    filters: list
    datasources: list
    measure_values: list = field(default_factory=list)
    sorts: dict = field(default_factory=dict)       # (ds, instance) -> [members]
    computed_sorts: list = field(default_factory=list)  # [(ref, direction, by_ref)]
    colors: dict = field(default_factory=dict)      # (ds, instance) -> {member: hex}
    formats: dict = field(default_factory=dict)     # (ds, instance) -> Tableau format
    extras: list = field(default_factory=list)      # analytics Tableau draws on top


@dataclass
class Zone:
    kind: str
    x: float
    y: float
    w: float
    h: float
    ref: str = None                 # worksheet name, or field for filter controls
    text: str = ""


@dataclass
class Dashboard:
    name: str
    width: int
    height: int
    zones: list
    phone_layout: bool = False


@dataclass
class Workbook:
    name: str
    datasources: dict
    parameters: dict
    worksheets: list
    dashboards: list
    actions: list = field(default_factory=list)     # [(kind, source dashboard or None)]


def load_xml(path):
    path = Path(path)
    if path.suffix.lower() == ".twbx":
        with zipfile.ZipFile(path) as z:
            inner = [n for n in z.namelist() if n.lower().endswith(".twb")]
            if not inner:
                raise ValueError(f"{path.name} contains no workbook")
            return ET.fromstring(z.read(inner[0]))
    return ET.fromstring(path.read_bytes())


def unquote(text):
    text = text or ""
    if len(text) > 1 and text[0] == text[-1] == '"':
        return text[1:-1].replace('\\"', '"')
    return text


def refs(text):
    """(data source, field) pairs. Shelves escape some characters with a backslash."""
    return [(m[1], re.sub(r"\\(.)", r"\1", m[2])) for m in REF.finditer(text or "")]


def _runs(node, path):
    if node is None:
        return ""
    return re.sub(r"\s+", " ", "".join(r.text or "" for r in node.iterfind(path))).strip()


def _calc_into(f, node):
    calc = node.find("calculation")
    if calc is None:
        return
    kind = calc.get("class")
    if kind == "categorical-bin":
        f.group_of = calc.get("column")
        f.bins = [(unquote(b.get("value")), [unquote(v.text) for v in b.findall("value")])
                  for b in calc.findall("bin")]
    elif calc.get("formula") is not None:
        f.formula = calc.get("formula")
        if kind == "bin":
            f.bin_size = calc.get("size") or calc.get("size-parameter")
            f.unsupported = "numeric bins"
    else:
        f.unsupported = f"calculation of class {kind}"


def _field(node):
    name = node.get("name")
    dtype = node.get("datatype")
    f = Field(name, node.get("caption") or name[1:-1], dtype if dtype in TYPES else "string",
              node.get("role") or "dimension")
    f.fmt = node.get("default-format")
    f.aliases = {unquote(a.get("key")): a.get("value") for a in node.findall("aliases/alias")}
    _calc_into(f, node)
    return f


def _colors(node):
    """Colours assigned to members, from every colour encoding below node."""
    out = {}
    for enc in node.iter("encoding"):
        if enc.get("attr") != "color":
            continue
        members = {unquote(b.text): m.get("to") for m in enc.findall("map")
                   for b in m.findall("bucket")}
        if members:
            out[enc.get("field")] = members
    return out


def _sort_members(node):
    return [unquote(b.text) for b in node.iter("bucket")]


def _group_field(node):
    """Older workbooks store groups and sets as <group> elements."""
    f = Field(node.get("name"), node.get("caption") or node.get("name")[1:-1])
    f.unsupported = "set or combined field"
    return f


def _datasource(node):
    ds = DataSource(node.get("name"), node.get("caption") or node.get("name"))
    for rec in node.iter("metadata-record"):
        if rec.get("class") != "column":
            continue
        name = rec.findtext("local-name")
        dtype = rec.findtext("local-type")
        if name:
            role = "measure" if dtype in ("integer", "real") else "dimension"
            ds.fields[name] = Field(name, name[1:-1], dtype if dtype in TYPES else "string", role)
    for col in node.findall("column"):
        ds.fields[col.get("name")] = _field(col)
    for grp in node.findall("group"):
        if grp.get("name") not in ds.fields:
            ds.fields[grp.get("name")] = _group_field(grp)
    style = node.find("style")
    if style is not None:
        ds.colors = _colors(style)
    for s in node.findall("default-sorts/manual-sort"):
        ds.sorts[s.get("column")] = _sort_members(s)
    ds.connections = sorted({c.get("class") for c in node.iter("connection")} - {"federated", None})
    graph = node.find("object-graph")
    if graph is not None:
        ds.table_count = max(1, len(graph.findall("./objects/object")))
    return ds


def _parameters(node):
    out = {}
    for col in node.findall("column"):
        span = col.find("range")
        span = span if span is not None else {}
        out[col.get("name")] = Parameter(
            col.get("name"), col.get("caption") or col.get("name")[1:-1], col.get("datatype"),
            col.get("value") or "", col.get("param-domain-type") or "any",
            [m.get("value") for m in col.iter("member")],
            span.get("min"), span.get("max"), span.get("granularity"))
    return out


def instance(ws, ref):
    """The Instance behind a shelf reference; plain field references are allowed."""
    ds, name = ref
    if ref in ws.instances:
        return ws.instances[ref]
    return Instance(ds, name, name, "None")


def _filter(node):
    found = refs(node.get("column"))
    if not found:
        return None
    ds, inst = found[0]
    groups = list(node.iter("groupfilter"))
    exclude = any(g.get("function") == "except" for g in groups)
    members = [unquote(g.get("member")) for g in groups if g.get("function") == "member"]
    span = next((g for g in groups if g.get("function") == "range"), None)
    low, high = node.findtext("min"), node.findtext("max")
    if span is not None:
        low, high = unquote(span.get("from")), unquote(span.get("to"))
    return Filter(ds, inst, node.get("class"), members, exclude, low, high,
                  node.get("kind") == "hide", node.get("context") == "true",
                  node.get("class") == "quantitative" and low is None and high is None)


def _table_calc(node):
    order = [r for o in node.findall("order") for r in refs(o.get("field"))]
    order += refs(node.get("ordering-field"))
    value = node.findtext("address/value")
    return TableCalc(node.get("type"), node.get("ordering-type"), order,
                     int(value) if value and re.fullmatch(r"-?\d+", value) else None)


def _worksheet(node, datasources):
    table = node.find("table")
    ws = Worksheet(node.get("name"), _runs(node.find("layout-options/title"), ".//run"),
                   [], refs(table.findtext("rows")), refs(table.findtext("cols")), [], {}, [], [])
    for dep in table.iter("datasource-dependencies"):
        ds = dep.get("datasource")
        if ds != "Parameters" and ds not in ws.datasources:
            ws.datasources.append(ds)
        for col in dep.findall("column"):
            if ds in datasources and col.get("name") not in datasources[ds].fields:
                datasources[ds].fields[col.get("name")] = _field(col)
        for ci in dep.findall("column-instance"):
            calcs = ci.findall("table-calc")
            ws.instances[(ds, ci.get("name"))] = Instance(
                ds, ci.get("name"), ci.get("column"), ci.get("derivation") or "None",
                _table_calc(calcs[0]) if calcs else None, len(calcs))
    for pane in table.findall("panes/pane"):
        mark = pane.find("mark")
        if mark is not None:
            ws.marks.append(mark.get("class"))
        for enc in pane.findall("encodings/*"):
            for ref in refs(enc.get("column")):
                if (enc.tag, ref) not in ws.encodings:
                    ws.encodings.append((enc.tag, ref))
    tags = {e.tag for e in table.iter()}
    ws.extras = [label for label, match in (("reference line", "reference-line"),
                                            ("trend line", "trend"), ("forecast", "forecast"),
                                            ("cluster", "cluster"))
                 if any(t.startswith(match) for t in tags)]
    for s in table.findall("view/manual-sort"):
        for ref in refs(s.get("column")):
            ws.sorts[ref] = _sort_members(s)
    for s in [*table.findall("view/computed-sort"), *table.findall("view/sort")]:
        by = refs(s.get("using"))
        for ref in refs(s.get("column")):
            ws.computed_sorts.append((ref, s.get("direction") or "ASC", by[0] if by else None))
    style = table.find("style")
    if style is not None:
        for key, members in _colors(style).items():
            for ref in refs(key):
                ws.colors[ref] = members
        for fmt in style.iter("format"):
            if fmt.get("attr") == "text-format":
                for ref in refs(fmt.get("field")):
                    ws.formats[ref] = fmt.get("value")
    for f in table.findall("view/filter"):
        parsed = _filter(f)
        if parsed is None:
            continue
        if parsed.instance == "[:Measure Names]":
            ws.measure_values = [r for m in parsed.members for r in refs(m)]
        else:
            ws.filters.append(parsed)
    return ws


def _dashboard(node):
    size = node.find("size")
    get = (lambda k, d: int(size.get(k) or d)) if size is not None else (lambda k, d: d)
    zones, seen = [], set()
    for z in node.iterfind("./zones//zone"):
        kind = z.get("type-v2") or z.get("type") or "sheet"
        if kind in ("layout-basic", "layout-flow", "empty") or z.get("id") in seen:
            continue
        seen.add(z.get("id"))
        x, y, w, h = (int(z.get(k) or 0) / 100000 for k in "xywh")
        ref = z.get("name") if kind == "sheet" else z.get("param")
        zones.append(Zone(kind, x, y, w, h, ref, _runs(z, ".//run") if kind == "text" else ""))
    return Dashboard(node.get("name"), get("maxwidth", 1280), get("maxheight", 720), zones,
                     node.find("devicelayouts/devicelayout") is not None)


def read(path):
    root = load_xml(path)
    datasources, parameters = {}, {}
    for node in root.findall("datasources/datasource"):
        if node.get("name") == "Parameters":
            parameters = _parameters(node)
        else:
            datasources[node.get("name")] = _datasource(node)
    sheets = [_worksheet(w, datasources) for w in root.findall("worksheets/worksheet")]
    boards = [_dashboard(d) for d in root.findall("dashboards/dashboard")]
    actions = []
    for a in root.findall("actions/*"):
        command, source = a.find("command"), a.find("source")
        kind = command.get("command").split(":")[-1] if command is not None else a.tag
        actions.append((kind, source.get("dashboard") if source is not None else None))
    return Workbook(re.sub(r"^[0-9a-f]{8}-", "", Path(path).stem), datasources, parameters, sheets, boards, actions)
