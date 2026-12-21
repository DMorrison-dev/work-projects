import json
import re
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parents[1]), str(Path(__file__).parent)]
from sample import WORKBOOK  # noqa: E402
from t2pbi import compare, dax, formula, privacy, reader, report  # noqa: E402
from t2pbi.__main__ import convert, main  # noqa: E402


FIELDS = {f"[{n}]": reader.Field(f"[{n}]", n, t) for n, t in
          {"a": "integer", "b": "integer", "s": "string", "d": "date", "k": "string"}.items()}
FIELDS["[lod]"] = reader.Field("[lod]", "lod", "integer", "measure", "{FIXED [k]: SUM([a])}")
FIELDS["[agg]"] = reader.Field("[agg]", "agg", "integer", "measure", "SUM([a])")
PARAMS = {"[p]": reader.Parameter("[p]", "Pick", "integer", "5", "any", [])}


def model():
    return dax.Model("T", dict(FIELDS), PARAMS, lambda n: n[1:-1], lambda n: "Pick value")


def translate(text, mode="column", addressing=None, unhide=()):
    tr = dax.Translator(model(), mode, addressing, unhide)
    return tr.top(formula.parse(text)), tr


def column(text):
    return translate(text)[0]


def measure(text, addressing=None):
    return translate(text, "measure", addressing)[0]


# -- parsing


def test_precedence_and_comments():
    assert formula.parse("1 + 2 * 3 // note") == \
        ("bin", "+", ("num", "1"), ("bin", "*", ("num", "2"), ("num", "3")))
    assert formula.parse("NOT [a] = 1 AND [b] = 2")[1] == "AND"


@pytest.mark.parametrize("text", ["IF [a] THEN 1", "SUM([a]", "{FIXED [a] SUM([b])}", "[a] ? 1"])
def test_bad_formulas_are_rejected(text):
    with pytest.raises(formula.FormulaError):
        formula.parse(text)


# -- null handling, where the two languages disagree


def test_less_than_is_false_for_null():
    assert column("IF [a] < 10 THEN 1 ELSE 0 END") == \
        "IF((NOT ISBLANK('T'[a]) && 'T'[a] < 10), 1, 0)"


def test_not_keeps_null_unknown():
    text = column("IF NOT [a] = 1 THEN 1 ELSE 0 END")
    assert "NOT ISBLANK('T'[a])" in text and "'T'[a] <> 1" in text


def test_addition_with_null_is_null():
    assert column("[a] + 1") == "IF(ISBLANK('T'[a]), BLANK(), ('T'[a] + 1))"


def test_equality_is_strict():
    assert "'T'[a] == 0" in column("IF [a] = 0 THEN 1 END")


def test_date_difference_and_weeks():
    assert "DATEDIFF(DATE(2026, 1, 1), 'T'[d], DAY)" in column("[d] - #2026-01-01#")
    assert "WEEKNUM('T'[d], 2)" in column("DATEPART('week', [d], 'monday')")


# -- level of detail


def test_fixed_keeps_only_its_dimensions():
    assert column("{FIXED [k]: SUM([a])}") == "CALCULATE(SUM('T'[a]), ALLEXCEPT('T', 'T'[k]))"
    assert column("{MAX([d])}") == "CALCULATE(MAX('T'[d]), REMOVEFILTERS('T'))"


def test_sum_of_fixed_counts_each_group_once():
    assert measure("SUM([lod])") == "SUMX(SUMMARIZE('T', 'T'[k], 'T'[lod]), 'T'[lod])"
    assert measure("MAX([lod])") == "MAX('T'[lod])"


def test_expression_dimension_gets_a_helper_column():
    text, tr = translate("{FIXED YEAR([d]): SUM([a])}")
    assert "ALLEXCEPT('T', 'T'[_calc 1])" in text and "_calc 1" in tr.m.helpers


# -- parameters


def test_parameter_follows_slicer_only_in_measures():
    assert "[Pick value]" in measure("SUM(IF [a] > [Parameters].[p] THEN 1 END)")
    text, tr = translate("[a] > [Parameters].[p]")
    assert "5" in text and tr.issues[0].level == "review"


# -- table calculations


ALONG = [("'T'[k]", None)]


def test_window_and_running_total():
    marks = "CALCULATETABLE(SUMMARIZE('T', 'T'[k]), ALLSELECTED('T'[k]))"
    assert measure("WINDOW_AVG(SUM([a]))", ALONG) == \
        f"AVERAGEX({marks}, CALCULATE(SUM('T'[a])))"
    assert measure("RUNNING_SUM(SUM([a]))", ALONG) == \
        f"SUMX(WINDOW(1, ABS, 0, REL, {marks}, ORDERBY('T'[k], ASC)), CALCULATE(SUM('T'[a])))"


def test_order_uses_the_sort_key():
    text = measure("LOOKUP(SUM([a]), -1)", [("'T'[k]", "'T'[k order]")])
    assert "OFFSET(-1" in text and "ORDERBY('T'[k order], ASC)" in text


def test_percent_of_total_keeps_hidden_members():
    calc = reader.TableCalc("PctTotal", "Field", [])
    tr = dax.Translator(model(), "measure", ALONG, {"'T'[k]"})
    assert tr.quick(calc, "SUM('T'[a])") == \
        "DIVIDE(SUM('T'[a]), CALCULATE(SUM('T'[a]), REMOVEFILTERS('T'[k])))"


@pytest.mark.parametrize("text,mode", [
    ("REGEXP_MATCH([s], 'x')", "column"), ("SUM(SUM([a]))", "measure"),
    ("[missing] + 1", "column"), ("INDEX()", "measure"), ("[a] + SUM([a])", "measure")])
def test_unsupported_is_never_silent(text, mode):
    with pytest.raises(dax.Unsupported):
        translate(text, mode)


# -- personal data


@pytest.mark.parametrize("name", ["student_id", "StudentFirstName", "Written By", "Offender Name",
                                  "Date of Birth", "NYSSIS_ID", "homeroomteacher", "stulat"])
def test_personal_fields_are_found(name):
    assert privacy.classify(name)


@pytest.mark.parametrize("name", ["school_name", "Student Gender", "Grade", "Course Name", "level"])
def test_ordinary_fields_are_left(name):
    assert privacy.classify(name) is None


# -- whole workbook


@pytest.fixture
def converted(tmp_path):
    source = tmp_path / "Sample.twb"
    source.write_text(WORKBOOK, encoding="utf-8")
    target, plan = convert(source, tmp_path / "out")
    return target, plan


def everything(folder):
    return "\n".join(p.read_text("utf-8") for p in folder.rglob("*") if p.is_file())


def visuals(target):
    return [json.loads(p.read_text("utf-8")) for p in target.rglob("visual.json")]


def test_statuses(converted):
    _, plan = converted
    assert {n: s["status"] for n, s in plan.sheets.items()} == \
        {"Levels": "converted", "Totals": "converted", "Shape Map": "not converted"}


def test_real_values_and_paths_do_not_reach_the_output(converted):
    target, plan = converted
    text = everything(target)
    assert "Realperson" not in text and "48213" not in text and "secret-server-path" not in text
    assert plan.scrub.real == {"Realperson, Zelda", "48213"}
    assert "Maple School" in text


def test_leak_check_finds_a_planted_value(converted):
    target, plan = converted
    (target / "note.txt").write_text("for Realperson, Zelda only", encoding="utf-8")
    assert privacy.find_leaks(target, plan.scrub.real) == ["note.txt"]


def test_dax_brackets_balance(converted):
    _, plan = converted
    for t in plan.tables.values():
        for item in [*t.columns.values(), *t.measures.values()]:
            bare = re.sub(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'|\[[^\]]*\]', "", item["expression"] or "")
            assert bare.count("(") == bare.count(")"), item["name"]


def test_parameter_filter_is_applied_inside_the_measure(converted):
    _, plan = converted
    total = next(m for m in plan.tables["ds1"].measures.values() if "Days Absent" in m["name"])
    assert "[Cutoff value]" in total["expression"] and "KEEPFILTERS(FILTER(" in total["expression"]


def test_manual_order_uses_a_separate_label_column(converted):
    _, plan = converted
    shown = plan.tables["ds1"].columns["level (shown)"]
    assert shown["sort_by"] == "level order"


def test_filter_control_keeps_the_selection_changeable(converted):
    target, _ = converted
    pages = {json.loads(p.read_text())["displayName"]: p.parent for p in target.rglob("page.json")}
    found = [json.loads(p.read_text()) for p in pages["Overview"].rglob("visual.json")]
    slicer = next(v for v in found if v["visual"]["visualType"] == "slicer")
    chart = next(v for v in found if v["visual"]["visualType"] == "barChart")
    assert "Maple School" in json.dumps(slicer) and "filterConfig" not in chart
    assert chart["position"]["width"] == 600 and chart["position"]["y"] == 80


def test_drawn_analytics_are_reported(tmp_path):
    source = tmp_path / "Lines.twb"
    source.write_text(WORKBOOK.replace("<mark class='Bar'/>",
                                       "<mark class='Bar'/><reference-line id='r1'/>"), "utf-8")
    _, plan = convert(source, tmp_path / "out")
    assert plan.sheets["Levels"]["status"] == "approximated"


def test_unconverted_sheet_is_named_on_the_page_and_in_the_report(converted):
    target, _ = converted
    boxes = [v for v in visuals(target) if v["visual"]["visualType"] == "textbox"]
    assert any("not converted" in json.dumps(v) for v in boxes)
    text = (target / "conversion-report.md").read_text("utf-8")
    assert "| Shape Map |  | Not converted | filled map or custom polygon |" in text


def test_existing_output_is_not_overwritten(converted, tmp_path):
    with pytest.raises(FileExistsError):
        convert(tmp_path / "Sample.twb", tmp_path / "out")


# -- nothing left out without a word


def variant(tmp_path, *changes):
    """Convert the sample after replacing text in it."""
    text = WORKBOOK
    for old, new in changes:
        assert old in text
        text = text.replace(old, new, 1)
    source = tmp_path / "Variant.twb"
    source.write_text(text, encoding="utf-8")
    return convert(source, tmp_path / "variant")


SCHOOL_FILTER = WORKBOOK[WORKBOOK.index("<filter class='categorical' column='[ds1].[none:school:nk]'>"):
                         WORKBOOK.index("</view>")].strip()
CONDITION = "<filter class='categorical' column='[ds1].[none:school:nk]'><groupfilter " \
            "function='filter' expression='{}'><groupfilter function='level-members' " \
            "level='[none:school:nk]'/></groupfilter></filter>"
TOP = "<filter class='categorical' column='[ds1].[none:school:nk]'><groupfilter count='3' end='{}' " \
      "function='end'><groupfilter direction='DESC' expression='SUM([absent])' function='order'>" \
      "<groupfilter function='level-members' level='[none:school:nk]'/></groupfilter>" \
      "</groupfilter></filter>"


def rows_of(plan, kind):
    return {name: (status, why) for name, _, status, why in report.items(plan)[kind]}


def test_every_item_gets_a_result(converted):
    _, plan = converted
    found = report.items(plan)
    assert len(found["Filters"]) == sum(len(w.filters) for w in plan.wb.worksheets)
    assert len(found["Dashboard objects"]) == sum(len(b.zones) for b in plan.wb.dashboards)
    assert [r[0] for r in found["Table calculations"]] == ["student_id (PctTotal)"]
    for rows in found.values():
        for _, _, status, why in rows:
            assert status in report.STATUS and why != report.FORGOTTEN[1]
            assert why or status in ("converted", "not used")


def test_data_source_filter_reaches_every_visual_and_fixed_formula(tmp_path):
    level = "<filter class='categorical' column='[level]'><groupfilter function='member' " \
            "level='[level]' member='&quot;Level 3&quot;'/></filter>"
    target, plan = variant(tmp_path, ("  </datasource>\n </datasources>",
                                      f"{level}</datasource>\n </datasources>"))
    table = plan.tables["ds1"]
    kept = table.columns["Kept by data source filters"]["expression"]
    assert kept == "(('Attendance'[level] == \"Level 3\"))"
    assert "[Kept by data source filters] = TRUE()" in table.columns["Days Absent"]["expression"]
    body = json.loads(next(target.rglob("report.json")).read_text("utf-8"))
    assert "Kept by data source filters" in json.dumps(body["filterConfig"])
    assert rows_of(plan, "Filters")["level"] == ("converted", "")


def test_sheets_are_not_shown_when_a_data_source_filter_is_lost(tmp_path):
    lost = "<filter class='categorical' column='[c_lod]'><groupfilter function='member' " \
           "level='[c_lod]' member='3'/></filter>"
    _, plan = variant(tmp_path, ("  </datasource>\n </datasources>",
                                 f"{lost}</datasource>\n </datasources>"))
    assert {s["status"] for s in plan.sheets.values()} == {"not converted"}


def test_filter_by_formula_is_applied(tmp_path):
    formula = CONDITION.format("[school] = &quot;Oak School&quot;")
    name_filter = WORKBOOK[WORKBOOK.index("<filter class='categorical' column='[ds1].[none:c_cut"):]
    name_filter = name_filter[:name_filter.index("</filter>") + 9]
    _, plan = variant(tmp_path, (name_filter, formula))
    total = next(m for m in plan.tables["ds1"].measures.values() if "Days Absent" in m["name"])
    assert "[school] == \"Oak School\"" in total["expression"]


def test_filter_by_aggregate_formula_stops_the_sheet(tmp_path):
    _, plan = variant(tmp_path, (SCHOOL_FILTER, CONDITION.format("SUM([absent]) &gt; 3")))
    assert plan.sheets["Levels"]["status"] == "not converted"


@pytest.mark.parametrize("end,direction", [("top", 2), ("bottom", 1)])
def test_top_filter(tmp_path, end, direction):
    target, plan = variant(tmp_path, (SCHOOL_FILTER, TOP.format(end)))
    found = [f for v in visuals(target) for f in v.get("filterConfig", {}).get("filters", [])
             if f["type"] == "TopN"]
    query = found[0]["filter"]["From"][0]["Expression"]["Subquery"]["Query"]
    assert query["Top"] == 3 and query["OrderBy"][0]["Direction"] == direction
    assert plan.sheets["Levels"]["status"] == "approximated"


def test_field_left_off_the_visual_is_named(tmp_path):
    _, plan = variant(tmp_path, ("<encodings><color column='[ds1].[none:level:nk]'/>",
                                 "<encodings><color column='[ds1].[none:level:nk]'/>"
                                 "<tooltip column='[ds1].[day]'/>"))
    texts = [i.text for i in plan.sheets["Levels"]["issues"]]
    assert '"day" on Tooltip was not converted.' in texts


def test_layout_differences_are_named_per_dashboard(tmp_path):
    image = "<zone h='5000' id='9' param='C:/Users/someone/logo.png' type-v2='bitmap' w='5000' " \
            "x='90000' y='0'/>"
    phone = "<devicelayouts><devicelayout name='Phone'/></devicelayouts></dashboard>"
    target, plan = variant(tmp_path, ("   </zone></zones>", f"{image}</zone></zones>"),
                           ("</dashboard>", phone),
                           ("name='Levels' w='60000'", "name='Levels' show-title='false' w='60000'"))
    notes = " ".join(plan.layout["Overview"])
    assert 'Image "logo.png": missing' in notes and "phone layout designed" in notes
    assert "someone" not in everything(target)
    chart = next(v for v in visuals(target) if v["visual"]["visualType"] == "barChart")
    title = chart["visual"]["visualContainerObjects"]["title"][0]["properties"]["show"]
    assert title == {"expr": {"Literal": {"Value": "false"}}}


# -- comparison


def csv_file(folder, name, text, encoding="utf-8"):
    path = folder / name
    path.write_text(text, encoding=encoding)
    return str(path)


def test_compare_allows_rounding_and_percent(tmp_path, capsys):
    a = csv_file(tmp_path, "a.csv", "School\tRate\tDays\nOak\t45.2%\t1,204\nElm\t50.0%\t3\n", "utf-16")
    b = csv_file(tmp_path, "b.csv", "school,rate,days\nOak,0.45187,1204\nElm,0.5,4\n")
    assert main(["compare", a, b]) == 1
    out = capsys.readouterr().out
    assert "3 of 4 numbers match" in out and "Elm | Days: Tableau 3, Power BI 4" in out


def test_compare_counts_missing_rows(tmp_path):
    a = [{"k": "x", "v": "1"}, {"k": "y", "v": "2"}]
    r = compare.compare(a, a[:1])
    assert r.rate == 0.5 and r.only_tableau == [("y",)]


def test_compare_refuses_ambiguous_rows():
    rows = [{"k": "x", "v": "1"}, {"k": "x", "v": "2"}]
    with pytest.raises(ValueError, match="repeat"):
        compare.compare(rows, rows)
