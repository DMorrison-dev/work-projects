"""Write a Power BI project (.pbip): a TMDL semantic model and a PBIR report.

Input is the plain description from plan.py. Nothing here depends on Tableau.
"""
import base64
import hashlib
import json
import re
import uuid
import zlib
from datetime import date, datetime
from pathlib import Path

SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/"
REPORT = SCHEMA + "item/report/definition/"
TYPES = {"string": "string", "integer": "int64", "real": "double", "boolean": "boolean",
         "date": "dateTime", "datetime": "dateTime"}
M_TYPES = {"string": "type text", "integer": "Int64.Type", "real": "type number",
           "boolean": "type logical", "date": "type date", "datetime": "type datetime"}
VISUALS = {"bar": "barChart", "column": "columnChart", "line": "lineChart", "area": "areaChart",
           "pie": "pieChart", "combo": "lineStackedColumnComboChart", "scatter": "scatterChart",
           "matrix": "pivotTable", "table": "tableEx", "cards": "multiRowCard"}
# Tableau's default 10-colour palette, so uncoloured fields keep their Tableau look.
PALETTE = ["#4E79A7", "#F28E2B", "#E15759", "#76B7B2", "#59A14F", "#EDC948", "#B07AA1", "#FF9DA7",
           "#9C755F", "#BAB0AC"]
THEME = "TableauColors.json"


def ident(*parts):
    """A stable 20-character id, so repeated runs give the same files."""
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:20]


def guid(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "t2pbi/" + "|".join(map(str, parts))))


def safe_name(text):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .") or "Report"


# -- semantic model -----------------------------------------------------------------


def tmdl_name(name):
    return "'" + name.replace("'", "''") + "'"


def _json_value(v):
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%dT%H:%M:%S")
    return v.isoformat() if isinstance(v, date) else v


def m_source(columns, rows):
    """An inline Power Query table, the same form Power BI's "Enter data" writes."""
    data = json.dumps([[_json_value(v) for v in row] for row in rows], ensure_ascii=False)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    packed = base64.b64encode(packer.compress(data.encode()) + packer.flush()).decode()
    text = lambda s: '"' + s.replace('"', '""') + '"'
    names = ", ".join(text(n) for n, _ in columns)
    types = ", ".join(f"{{{text(n)}, {M_TYPES[t]}}}" for n, t in columns)
    return ["let",
            "    Source = Table.FromRows(Json.Document(Binary.Decompress(Binary.FromText("
            f'"{packed}", BinaryEncoding.Base64), Compression.Deflate)), {{{names}}}),',
            f'    Typed = Table.TransformColumnTypes(Source, {{{types}}}, "en-US")',
            "in",
            "    Typed"]


def _column(table, col):
    head = f"\tcolumn {tmdl_name(col['name'])}"
    if col.get("expression") is not None:
        head += f" = {col['expression']}"
    lines = [head, f"\t\tdataType: {TYPES[col['dtype']]}"]
    if col.get("hidden"):
        lines.append("\t\tisHidden")
    if col.get("format"):
        lines.append(f"\t\tformatString: {col['format']}")
    lines += [f"\t\tlineageTag: {guid(table, 'column', col['name'])}", "\t\tsummarizeBy: none"]
    if col.get("expression") is None:
        lines.append(f"\t\tsourceColumn: {col['name']}")
    if col.get("sort_by"):
        lines.append(f"\t\tsortByColumn: {tmdl_name(col['sort_by'])}")
    return lines + [""]


def _measure(table, m):
    lines = [f"\tmeasure {tmdl_name(m['name'])} = {m['expression']}"]
    if m.get("format"):
        lines.append(f"\t\tformatString: {m['format']}")
    if m.get("hidden"):
        lines.append("\t\tisHidden")
    return lines + [f"\t\tlineageTag: {guid(table, 'measure', m['name'])}", ""]


def table_tmdl(name, columns, measures, source_rows):
    lines = [f"table {tmdl_name(name)}", f"\tlineageTag: {guid('table', name)}", ""]
    for m in measures:
        lines += _measure(name, m)
    for c in columns:
        lines += _column(name, c)
    base = [(c["name"], c["dtype"]) for c in columns if c.get("expression") is None]
    lines += [f"\tpartition {tmdl_name(name)} = m", "\t\tmode: import", "\t\tsource ="]
    lines += ["\t\t\t\t" + s for s in m_source(base, source_rows)]
    return "\n".join(lines) + "\n"


def _table_rows(table):
    columns = [table["rows"][c["name"]] for c in table["columns"] if c.get("expression") is None]
    return [list(r) for r in zip(*columns)]


def write_model(folder, project):
    tables = {}
    for t in project["tables"]:
        columns = t["columns"]
        rows = _table_rows(t)
        if not any(c.get("expression") is None for c in columns):
            # A table needs one real column to hold rows.
            columns = [{"name": "Row", "dtype": "integer", "hidden": True}, *columns]
            rows = [[i + 1] for i in range(100)]
        tables[t["name"]] = table_tmdl(t["name"], columns, t["measures"], rows)
    for p in project["parameters"]:
        column = {"name": p["column"], "dtype": p["dtype"]}
        measure = {"name": p["measure"], "expression": p["expression"]}
        tables[p["table"]] = table_tmdl(p["table"], [column], [measure],
                                        [[v] for v in p["values"]])
    definition = folder / "definition"
    _text(folder / "definition.pbism", json.dumps({
        "$schema": SCHEMA + "item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.2", "settings": {}}, indent=2))
    _text(definition / "database.tmdl", "database\n\tcompatibilityLevel: 1600\n")
    order = json.dumps(list(tables), ensure_ascii=False)
    _text(definition / "model.tmdl", "\n".join(
        ["model Model", "\tculture: en-US", "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
         "\tsourceQueryCulture: en-US", "", "annotation __PBI_TimeIntelligenceEnabled = 0", "",
         f"annotation PBI_QueryOrder = {order}", ""]
        + [f"ref table {tmdl_name(t)}" for t in tables]) + "\n")
    for i, (name, text) in enumerate(tables.items()):
        file = safe_name(name)
        clash = [n for n in list(tables)[:i] if safe_name(n).lower() == file.lower()]
        _text(definition / "tables" / f"{file}{'_' + str(i) if clash else ''}.tmdl", text)


# -- report ----------------------------------------------------------------------------


def lit(value):
    return {"expr": {"Literal": {"Value": value}}}


def text_literal(text):
    return "'" + text.replace("'", "''") + "'"


def value_literal(value, dtype):
    if value is None:
        return "null"
    value = str(value)
    if dtype == "integer":
        return f"{int(float(value))}L"
    if dtype == "real":
        return f"{float(value)}D"
    if dtype == "boolean":
        return value.lower()
    if dtype in ("date", "datetime"):
        stamp = value.strip("#").replace(" ", "T")
        return f"datetime'{stamp if 'T' in stamp else stamp + 'T00:00:00'}'"
    return text_literal(value)


def field_expr(ref, source=None):
    kind, prop = ("Measure", ref["measure"]) if "measure" in ref else ("Column", ref["column"])
    where = {"Source": source} if source else {"Entity": ref["table"]}
    return {kind: {"Expression": {"SourceRef": where}, "Property": prop}}


def query_ref(ref):
    return f"{ref['table']}.{ref.get('measure') or ref['column']}"


def projection(ref, active=False):
    out = {"field": field_expr(ref), "queryRef": query_ref(ref),
           "nativeQueryRef": ref.get("measure") or ref["column"]}
    if active:
        out["active"] = True
    return out


def filter_body(ref, spec):
    """The semantic filter for a list of members, a range or a top N."""
    column = field_expr(ref, "t")
    dtype = spec["dtype"]
    if spec["kind"] == "top":
        return _top_body(ref, spec, column)
    if spec["kind"] == "in":
        test = {"In": {"Expressions": [column], "Values": [
            [{"Literal": {"Value": value_literal(v, dtype)}}] for v in spec["values"]]}}
        if spec.get("exclude"):
            test = {"Not": {"Expression": test}}
    else:
        side = lambda kind, v: {"Comparison": {
            "ComparisonKind": kind, "Left": column,
            "Right": {"Literal": {"Value": value_literal(v, dtype)}}}}
        tests = ([side(2, spec["low"])] if spec.get("low") else []) + \
                ([side(4, spec["high"])] if spec.get("high") else [])
        test = tests[0] if len(tests) == 1 else {"And": {"Left": tests[0], "Right": tests[1]}}
    return {"Version": 2, "From": [{"Name": "t", "Entity": ref["table"], "Type": 0}],
            "Where": [{"Condition": test}]}


def _top_body(ref, spec, column):
    table = {"Name": "t", "Entity": ref["table"], "Type": 0}
    by = field_expr({"measure": spec["by"]}, "t")
    query = {"Version": 2, "From": [table], "Select": [{**column, "Name": "field"}],
             "OrderBy": [{"Direction": 2 if spec["descending"] else 1, "Expression": by}],
             "Top": spec["count"]}
    return {"Version": 2, "From": [
        {"Name": "subquery", "Expression": {"Subquery": {"Query": query}}, "Type": 2}, table],
        "Where": [{"Condition": {"In": {"Expressions": [column],
                                        "Table": {"SourceRef": {"Source": "subquery"}}}}}]}


def _filter_ref(spec, table):
    key = "measure" if "measure" in spec else "column"
    return {key: spec[key], "table": table}


def filter_config(filters, table, seed):
    out = []
    for i, spec in enumerate(filters):
        ref = _filter_ref(spec, table)
        out.append({"name": ident(seed, "filter", i), "field": field_expr(ref),
                    "type": {"in": "Categorical", "top": "TopN"}.get(spec["kind"], "Advanced"),
                    "filter": filter_body(ref, spec), "howCreated": "User"})
    return {"filters": out}


def _title(title, size=None):
    text = title.get("text", "")
    value = {"expr": field_expr(title)} if "measure" in title else lit(text_literal(text))
    props = {"show": lit("false" if title.get("hidden") else "true"), "text": value}
    if size:
        props["fontSize"] = lit(f"{size}D")
    return [{"properties": props}]


def _solid(hex_color):
    return {"solid": {"color": lit(f"'{hex_color}'")}}


def _member_colors(colors, table):
    out = []
    ref = {"column": colors["column"], "table": table}
    for member, hex_color in colors["map"].items():
        try:
            literal = value_literal(member, colors["dtype"])
        except ValueError:
            continue
        out.append({"properties": {"fill": _solid(hex_color)}, "selector": {"data": [{"scopeId": {
            "Comparison": {"ComparisonKind": 0, "Left": field_expr(ref),
                           "Right": {"Literal": {"Value": literal}}}}}]}})
    return out


def _cell_color(visual):
    """Conditional formatting for matrix cells."""
    if visual.get("shade"):
        prop = "backColor"
        end = lambda color: {"color": {"Literal": {"Value": f"'{color}'"}}}
        color = {"expr": {"FillRule": {"Input": field_expr(visual["shade"]), "FillRule": {
            "linearGradient2": {"min": end("#DEEBF7"), "max": end("#4E79A7"),
                                "nullColoringStrategy": {"strategy": {
                                    "Literal": {"Value": "'noColor'"}}}}}}}}
    else:
        prop = "fontColor" if visual.get("paint_text") else "backColor"
        color = {"expr": field_expr(visual["paint"])}
    return [{"properties": {prop: {"solid": {"color": color}}},
             "selector": {"data": [{"dataViewWildcard": {"matchingOption": 1}}],
                          "metadata": query_ref(ref)}}
            for ref in visual["roles"]["Values"]]


def _objects(visual):
    kind, out = visual["type"], {}
    if kind == "matrix":
        out["subTotals"] = [{"properties": {"rowSubtotals": lit("false"),
                                            "columnSubtotals": lit("false")}}]
        out["rowHeaders"] = [{"properties": {"stepped": lit("false"), "autoExpand": lit("true"),
                                             "showExpandCollapseButtons": lit("false")}}]
        values = []
        if visual.get("on_rows"):
            values.append({"properties": {"valuesOnRow": lit("true")}})
        if visual.get("shade") or visual.get("paint"):
            values += _cell_color(visual)
        if values:
            out["values"] = values
    elif kind == "table":
        out["total"] = [{"properties": {"totals": lit("false")}}]
    elif kind not in ("cards", "scatter"):
        if visual.get("labels"):
            out["labels"] = [{"properties": {"show": lit("true")}}]
    if visual.get("colors") and kind not in ("matrix", "table", "cards"):
        out["dataPoint"] = _member_colors(visual["colors"], visual["table"])
    return out


def _sort(visual):
    if visual.get("sort"):
        ref = visual["sort"]["ref"]
        way = "Descending" if visual["sort"]["descending"] else "Ascending"
        return {"sort": [{"field": field_expr(ref), "direction": way}]}
    # Power BI sorts charts by value unless told otherwise. Tableau sorts by the dimension.
    along = visual["roles"].get("Category") or []
    if along and visual["type"] != "scatter":
        return {"sort": [{"field": field_expr(r), "direction": "Ascending"} for r in along],
                "isDefaultSort": False}
    return None


def data_visual(visual, seed):
    state = {}
    for role, found in visual["roles"].items():
        if found:
            active = role in ("Category", "Rows", "Columns")
            state[role] = {"projections": [projection(r, active) for r in found]}
    query = {"queryState": state}
    sort = _sort(visual)
    if sort:
        query["sortDefinition"] = sort
    body = {"visualType": VISUALS[visual["type"]], "query": query,
            "objects": _objects(visual),
            "visualContainerObjects": {"title": _title(visual["title"])},
            "drillFilterOtherVisuals": True}
    out = {"visual": body}
    if visual.get("filters"):
        out["filterConfig"] = filter_config(visual["filters"], visual["table"], seed)
    return out


def slicer(visual, seed):
    ref = {"column": visual["column"], "table": visual["table"]}
    mode = "'Basic'" if visual.get("list") else "'Dropdown'"
    objects = {"data": [{"properties": {"mode": lit(mode)}}],
               "header": [{"properties": {"show": lit("false")}}],
               "selection": [{"properties": {
                   # "single" is one click, one value; "strict" also never allows none or several
                   "singleSelect": lit("true" if visual["single"] else "false"),
                   "strictSingleSelect": lit("true" if visual.get("strict") else "false")}}]}
    spec = visual.get("selection")
    if visual.get("default") is not None:
        spec = {"kind": "in", "values": [visual["default"]], "dtype": visual["dtype"]}
    if spec:
        objects["general"] = [{"properties": {"filter": {"filter": filter_body(ref, spec)}}}]
    return {"visual": {"visualType": "slicer",
                       "query": {"queryState": {"Values": {"projections": [projection(ref, True)]}}},
                       "objects": objects,
                       "visualContainerObjects": {"title": _title({"text": visual["title"]}, 9)},
                       "drillFilterOtherVisuals": True}}


def textbox(visual, seed):
    run = {"value": visual["text"], "textStyle": {"fontSize": f"{visual.get('size', 11)}pt"}}
    return {"visual": {"visualType": "textbox", "objects": {"general": [
        {"properties": {"paragraphs": [{"textRuns": [run]}]}}]}, "drillFilterOtherVisuals": True}}


def _kept_rows(project):
    """Report-wide filters that stand in for Tableau's data source filters."""
    spec = {"kind": "in", "values": ["true"], "dtype": "boolean"}
    found = [filter_config([{**spec, "column": t["kept"]}], t["name"], "report " + t["name"])
             ["filters"][0] for t in project["tables"] if t.get("kept")]
    return {"filterConfig": {"filters": found}} if found else {}


def write_report(folder, project, model_folder):
    definition = folder / "definition"
    _json(folder / "definition.pbir", {
        "$schema": SCHEMA + "item/report/definitionProperties/2.0.0/schema.json",
        "version": "4.0", "datasetReference": {"byPath": {"path": f"../{model_folder}"}}})
    _json(definition / "version.json", {
        "$schema": REPORT + "versionMetadata/1.0.0/schema.json", "version": "2.0.0"})
    _json(definition / "report.json", {
        "$schema": REPORT + "report/3.0.0/schema.json",
        "themeCollection": {"customTheme": {
            "name": THEME, "type": "RegisteredResources",
            "reportVersionAtImport": {"visual": "2.0.0", "report": "3.0.0", "page": "2.0.0"}}},
        "resourcePackages": [{"name": "RegisteredResources", "type": "RegisteredResources",
                              "items": [{"name": THEME, "path": THEME, "type": "CustomTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True},
        **_kept_rows(project)})
    _json(folder / "StaticResources" / "RegisteredResources" / THEME,
          {"name": THEME, "dataColors": PALETTE})
    page_ids = []
    for n, page in enumerate(project["pages"]):
        pid = ident("page", n, page["name"])
        page_ids.append(pid)
        ids = [ident(pid, i, v["type"]) for i, v in enumerate(page["visuals"])]
        body = {"$schema": REPORT + "page/2.0.0/schema.json", "name": pid,
                "displayName": page["name"], "displayOption": "FitToPage",
                "height": page["height"], "width": page["width"]}
        links = [{"source": ids[a], "target": ids[b], "type": f"{mode}Filter"
                  if mode == "Highlight" else "DataFilter" if mode == "Filter" else mode}
                 for a, b, mode in page.get("interactions", [])]
        if links:
            body["visualInteractions"] = links
        _json(definition / "pages" / pid / "page.json", body)
        for i, v in enumerate(page["visuals"]):
            build = {"slicer": slicer, "text": textbox}.get(v["type"], data_visual)
            place = {"x": round(v["x"], 2), "y": round(v["y"], 2), "z": i * 1000,
                     "height": round(max(v["h"], 1), 2), "width": round(max(v["w"], 1), 2),
                     "tabOrder": i * 1000}
            _json(definition / "pages" / pid / "visuals" / ids[i] / "visual.json",
                  {"$schema": REPORT + "visualContainer/2.0.0/schema.json", "name": ids[i],
                   "position": place, **build(v, ids[i])})
    _json(definition / "pages" / "pages.json", {
        "$schema": REPORT + "pagesMetadata/1.0.0/schema.json", "pageOrder": page_ids,
        "activePageName": page_ids[0] if page_ids else ""})


def _platform(kind, name):
    return {"$schema": SCHEMA + "gitIntegration/platformProperties/2.0.0/schema.json",
            "metadata": {"type": kind, "displayName": name},
            "config": {"version": "2.0", "logicalId": guid(kind, name)}}


def _text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _json(path, value):
    _text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def write(out, project):
    """Write the project under out and return the path of the .pbip file."""
    name = safe_name(project["name"])
    root = Path(out) / name
    model, report = f"{name}.SemanticModel", f"{name}.Report"
    write_model(root / model, project)
    write_report(root / report, project, model)
    _json(root / model / ".platform", _platform("SemanticModel", name))
    _json(root / report / ".platform", _platform("Report", name))
    _json(root / f"{name}.pbip", {
        "$schema": SCHEMA + "pbip/pbipProperties/1.0.0/schema.json", "version": "1.0",
        "artifacts": [{"report": {"path": report}}], "settings": {"enableAutoRecovery": True}})
    return root / f"{name}.pbip"
