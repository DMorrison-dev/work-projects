"""Command line: python -m t2pbi convert | compare"""
import argparse
import csv
import shutil
import sys
import tempfile
from pathlib import Path

from . import compare, privacy, reader, report, writer
from .plan import Plan


def convert(source, out, personal=(), rows=2000):
    """Convert one workbook. Returns (project folder, plan)."""
    plan = Plan(reader.read(source), personal, rows)
    project = plan.build()
    target = Path(out) / writer.safe_name(project["name"])
    if target.exists():
        raise FileExistsError(f"{target} already exists. Move it or choose another folder")
    with tempfile.TemporaryDirectory() as tmp:
        built = writer.write(tmp, project).parent
        (built / "conversion-report.md").write_text(report.markdown(plan), encoding="utf-8")
        _test_data(built / "test-data", project)
        leaks = privacy.find_leaks(built, plan.scrub.real)
        if leaks:
            raise RuntimeError("Stopped: real personal values were found in the output, so nothing "
                               "was saved. Files: " + ", ".join(leaks))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(built, target)
    return target, plan


def _test_data(folder, project):
    """The made-up rows as CSV, so Tableau can be pointed at the same data for a comparison."""
    folder.mkdir()
    for table in project["tables"]:
        source = [c for c in table["columns"] if "source" in c]
        if not source:
            continue
        with open(folder / f"{writer.safe_name(table['name'])}.csv", "w", newline="",
                  encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([c["source"][1:-1] for c in source])
            w.writerows(zip(*(table["rows"][c["name"]] for c in source)))


def _convert(args):
    failed = 0
    for source in args.workbook:
        try:
            target, plan = convert(source, args.out, args.personal, args.rows)
        except (OSError, ValueError, RuntimeError) as e:
            print(f"{Path(source).name}: {e}", file=sys.stderr)
            failed += 1
            continue
        s = report.summary(plan)["Worksheets"]
        print(f"{target}: {s['converted']} sheets converted, {s['approximated']} approximated, "
              f"{s['not converted']} not converted")
    return 1 if failed else 0


def _compare(args):
    names = dict(m.split("=", 1) for m in args.map)
    try:
        r = compare.compare(compare.load(args.tableau), compare.load(args.powerbi), names, args.key)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"{r.matched} of {r.compared} numbers match. Match rate {r.rate:.2%}")
    for key, column, a, b in r.differences[:args.show]:
        print(f"  {' / '.join(key) or 'total'} | {column}: Tableau {a or 'blank'}, "
              f"Power BI {b or 'blank'}")
    for side, rows in (("Tableau", r.only_tableau), ("Power BI", r.only_powerbi)):
        for key in rows[:args.show]:
            print(f"  Only in {side}: {' / '.join(key)}")
    return 0 if r.rate == 1 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="t2pbi", description="Draft Tableau to Power BI converter")
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("convert", help="convert .twb or .twbx files")
    p.add_argument("workbook", nargs="+")
    p.add_argument("--out", default="converted")
    p.add_argument("--personal", action="append", default=[], metavar="FIELD",
                   help="treat this field as personal data (repeatable)")
    p.add_argument("--rows", type=int, default=2000, help="made-up rows per table")
    p.set_defaults(run=_convert)
    p = sub.add_parser("compare", help="compare Tableau and Power BI exports of one sheet")
    p.add_argument("tableau")
    p.add_argument("powerbi")
    p.add_argument("--map", action="append", default=[], metavar="TABLEAU=POWERBI")
    p.add_argument("--key", action="append", metavar="COLUMN", help="row-label column (repeatable)")
    p.add_argument("--show", type=int, default=20)
    p.set_defaults(run=_compare)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
