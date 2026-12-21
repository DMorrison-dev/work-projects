"""Compare a Tableau export with a Power BI export of the same sheet."""
import csv
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


@dataclass
class Result:
    compared: int = 0
    matched: int = 0
    differences: list = field(default_factory=list)     # (row key, column, tableau, power bi)
    only_tableau: list = field(default_factory=list)
    only_powerbi: list = field(default_factory=list)

    @property
    def rate(self):
        """Share of numbers that match. A row found on one side only counts as a miss."""
        total = self.compared + len(self.only_tableau) + len(self.only_powerbi)
        return self.matched / total if total else 0.0


def load(path):
    """Rows of a CSV or tab-separated export. Tableau crosstabs are UTF-16 with tabs."""
    data = open(path, "rb").read()
    text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    first = text.split("\n", 1)[0]
    return list(csv.DictReader(text.splitlines(), delimiter="\t" if "\t" in first else ","))


def number(text):
    """(value, half a unit of its last shown digit), or None when the text is not a number."""
    text = (text or "").strip()
    bare = re.sub(r"[,$\s]", "", text.strip("()"))
    percent = bare.endswith("%")
    try:
        value = Decimal(bare.rstrip("%"))
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    half = Decimal(5).scaleb(value.as_tuple().exponent - 1)
    if text.startswith("(") and text.endswith(")"):
        value = -value
    return (value / 100, half / 100) if percent else (value, half)


def _key(name):
    return re.sub(r"[^a-z0-9%]+", "", name.lower())


def compare(tableau, powerbi, names=None, keys=None):
    """names maps Tableau column names to Power BI ones. keys lists the row-label columns."""
    names = names or {}
    if not tableau or not powerbi:
        raise ValueError("one of the exports has no rows")
    theirs = {_key(c): c for c in powerbi[0]}
    pairs = {c: names.get(c) or theirs.get(_key(c)) for c in tableau[0]}
    missing = [c for c, p in pairs.items() if p not in powerbi[0]]
    if missing:
        raise ValueError("no matching Power BI column for: " + ", ".join(missing)
                         + ". Use --map \"Tableau name=Power BI name\"")
    if keys:
        unknown = [k for k in keys if k not in pairs]
        if unknown:
            raise ValueError("not a Tableau column: " + ", ".join(unknown))
        labels = keys
    else:
        labels = [c for c, p in pairs.items()
                  if any(r[c] and number(r[c]) is None for r in tableau)
                  or any(r[p] and number(r[p]) is None for r in powerbi)]
    values = [c for c in pairs if c not in labels]
    if not values:
        raise ValueError("no number columns to compare")
    left = _index(tableau, labels, "Tableau")
    right = _index(powerbi, [pairs[c] for c in labels], "Power BI")
    out = Result()
    for key, a in left.items():
        if key not in right:
            out.only_tableau.append(key)
            continue
        for c in values:
            x, y = a[c], right[key][pairs[c]]
            p, q = number(x), number(y)
            if p is None and q is None:
                continue                    # blank on both sides
            out.compared += 1
            if p and q and abs(p[0] - q[0]) <= max(p[1], q[1]):
                out.matched += 1
            else:
                out.differences.append((key, c, x, y))
    out.only_powerbi = [k for k in right if k not in left]
    return out


def _index(rows, labels, side):
    out, repeated = {}, defaultdict(int)
    for r in rows:
        key = tuple((r[c] or "").strip() for c in labels)
        repeated[key] += 1
        out[key] = r
    twice = sum(n > 1 for n in repeated.values())
    if twice:
        raise ValueError(f"{twice} row labels repeat in the {side} export, so rows cannot be "
                         "paired. Name the label columns with --key")
    return out
