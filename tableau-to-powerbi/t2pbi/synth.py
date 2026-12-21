"""Generate made-up rows for one table.

Values for ordinary categories come from the workbook itself (filter lists,
groups, formulas), so filters and groups have something to match. Personal
fields always get invented values. No source row is ever read.
"""
import random
import re
import zlib
from datetime import date, timedelta

from . import formula as F
from . import privacy

PEOPLE = 300
DEFAULTS = [
    (r"grade", ["K", "1", "2", "3", "4", "5", "6", "7", "8"]),
    (r"gender|\bsex\b", ["F", "M"]),
    (r"race|ethnic", ["Asian", "Black", "Hispanic", "White", "Multiracial"]),
    (r"school_?year", ["2023-2024", "2024-2025", "2025-2026"]),
    (r"^(has|is)_|_flag$|\biep\b|\bell\b|\benl\b|poverty|lep", ["N", "Y"]),
    (r"school|building|location", ["North School", "South School", "East School", "West School"]),
    (r"subject", ["ELA", "Math"]),
    (r"language", ["English", "Spanish", "Arabic"]),
    (r"cohort", ["2022", "2023", "2024", "2025"]),
]
PER_PERSON = r"grade|gender|sex|race|ethnic|iep|ell|enl|lep|poverty|cohort|school(?!.*year)|building|" \
             r"location|homeroom|language|disab|504"


def _rng(*seed):
    return random.Random(zlib.crc32("|".join(map(str, seed)).encode()))


def harvest(ds, worksheets, trees, personal):
    """Member values named in the workbook: {field: {value: weight}}."""
    found = {}

    def add(name, value, weight=1):
        if name in ds.fields and name not in personal and value not in (None, "", "%null%", "%all%"):
            bag = found.setdefault(name, {})
            bag[value] = max(bag.get(value, 0), weight)

    for f in ds.fields.values():
        for key in f.aliases:
            add(f.name, key)
        for _, members in f.bins or []:
            for m in members:
                add(f.group_of, m)
    for ws in worksheets:
        plain = {k: i.column for k, i in ws.instances.items()
                 if k[0] == ds.name and i.derivation == "None"}
        for flt in ws.filters:
            column = plain.get((flt.ds, flt.instance), flt.instance)
            for m in flt.members:
                add(column, m, 1 if flt.exclude else 4)
        for ref, members in ws.sorts.items():
            for m in members:
                add(plain.get(ref, ref[1]), m)
    for flt in ds.filters:
        for m in flt.members:
            add(flt.instance, m, 1 if flt.exclude else 12)
    for tree in trees.values():
        for node in F.walk(tree):
            _from_condition(node, add)
    return found


def _from_condition(node, add):
    pairs = []
    if node[0] == "bin" and node[1] in ("=", "<>"):
        pairs = [(node[2], node[3]), (node[3], node[2])]
    elif node[0] == "in":
        pairs = [(node[1], item) for item in node[2]]
    elif node[0] == "case":
        pairs = [(node[1], match) for match, _ in node[2]]
    elif node[0] == "call" and node[1] in ("CONTAINS", "STARTSWITH") and len(node[2]) == 2:
        pairs = [tuple(node[2])]
    for left, right in pairs:
        if left[0] == "call" and left[1] in ("LEFT", "STR", "INT", "FLOAT", "UPPER") and left[2]:
            left = left[2][0]
        if left[0] == "field" and right[0] in ("str", "num"):
            add(left[1], right[1], 2)


def _dates(ds, trees, parameters):
    """A date span that covers the dates the workbook mentions."""
    seen = []
    for tree in trees.values():
        for node in F.walk(tree):
            if node[0] == "date" or (node[0] == "call" and node[1] == "DATE"
                                     and node[2] and node[2][0][0] == "str"):
                seen.append(node[1] if node[0] == "date" else node[2][0][1])
    seen += [p.value.strip("#") for p in parameters.values() if p.dtype in ("date", "datetime")]
    days = []
    for text in seen:
        m = re.match(r"(\d{4})-(\d\d)-(\d\d)", text or "")
        if m:
            days.append(date(*map(int, m.groups())))
    end = max(days, default=date(2026, 6, 12)) + timedelta(days=30)
    start = max(min(days, default=end), end - timedelta(days=3 * 365))
    start = min(start, end - timedelta(days=270))
    return [d for d in (start + timedelta(days=n) for n in range((end - start).days))
            if d.weekday() < 5]


def _convert(value, dtype):
    try:
        if dtype == "integer":
            return int(float(value))
        if dtype == "real":
            return float(value)
        if dtype == "boolean":
            return str(value).lower() == "true"
    except ValueError:
        return None
    return value


def _pool(f, bag):
    """(values, weights) to draw from, or None for a free number."""
    label = privacy._snake(f.caption)
    if bag:
        items = [(_convert(v, f.dtype), w) for v, w in bag.items()]
        items = [(v, w) for v, w in items if v is not None]
        if len(items) > 1 or (items and f.dtype == "string"):
            if len(items) == 1 and f.dtype == "string":
                items.append((f"Other {f.caption}", 1))
            return [v for v, _ in items], [w for _, w in items]
    if f.dtype == "string":
        for pattern, values in DEFAULTS:
            if re.search(pattern, label):
                return values, None
        return [f"{f.caption} {c}" for c in "ABCDE"], None
    if f.dtype == "boolean":
        return [True, False], None
    if re.search(r"year", label):
        return [2023, 2024, 2025, 2026], None
    return None


def _number(f, rng):
    label = privacy._snake(f.caption)
    if f.dtype == "integer":
        if re.search(r"score|scale|rit", label):
            return rng.randint(150, 650)
        return rng.randint(0, 40) if re.search(r"count|days|num", label) else rng.randint(0, 100)
    if re.search(r"pct|percent|rate|%", label):
        return round(rng.uniform(0.3, 1), 3)
    return round(rng.uniform(0, 100), 1)


def rows(ds, wanted, worksheets, trees, parameters, personal, count=2000):
    """{field: [values]} for the wanted source fields."""
    bags = harvest(ds, worksheets, trees, personal)
    days = _dates(ds, trees, parameters)
    out = {}
    order = _rng(ds.name, "order")
    who = [i % PEOPLE for i in range(count)]
    when = [order.choice(days) for _ in range(count)]
    for name in wanted:
        f = ds.fields[name]
        rng = _rng(ds.name, name)
        label = privacy._snake(f.caption)
        kind = personal.get(name)
        if kind:
            staff = bool(re.search(r"teacher|staff|homeroom|written|author|employee|referred", label))
            people = [p % 25 if staff else p for p in who]
            offset = 2000 if staff else 0
            if f.dtype in ("date", "datetime"):
                born = [date(2010, 1, 1) + timedelta(days=(p * 37) % 3650) for p in range(PEOPLE)]
                out[name] = [born[p] for p in people]
            else:
                out[name] = [privacy.fake(kind, p, f.dtype, offset) for p in people]
            continue
        if f.dtype in ("date", "datetime"):
            out[name] = when
            continue
        pool = _pool(f, bags.get(name))
        if pool is None:
            out[name] = [_number(f, rng) for _ in range(count)]
        elif re.search(PER_PERSON, label):
            each = rng.choices(pool[0], pool[1], k=PEOPLE)
            out[name] = [each[p] for p in who]
        else:
            out[name] = rng.choices(pool[0], pool[1], k=count)
    return out
