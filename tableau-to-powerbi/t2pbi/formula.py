"""Parse Tableau calculated-field formulas into a small tuple-based syntax tree.

Nodes:
  ("num", text) ("str", text) ("date", text) ("bool", bool) ("null",)
  ("field", name) ("param", name)
  ("un", op, x) ("bin", op, a, b) ("in", x, [items])
  ("call", NAME, [args]) ("if", [(cond, value)], else_or_None)
  ("case", x, [(match, value)], else_or_None)
  ("lod", FIXED|INCLUDE|EXCLUDE, [dims], expr)
"""
import re


class FormulaError(ValueError):
    """The formula uses syntax this parser does not know."""


_TOKEN = re.compile(r"""
    (?P<ws>\s+|//[^\n]*|/\*.*?\*/)
  | (?P<num>\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)
  | (?P<date>\#[^#\n]*\#)
  | (?P<str>"(?:[^"]|"")*"|'(?:[^']|'')*')
  | (?P<ref>\[(?:[^\]]|\]\])*\](?:\.\[(?:[^\]]|\]\])*\])?)
  | (?P<op><>|!=|==|>=|<=|[-+*/%^=<>(),{}:])
  | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
""", re.X | re.S)

_RESERVED = {"THEN", "ELSE", "ELSEIF", "END", "WHEN", "AND", "OR", "IN"}


def tokenize(text):
    pos, out = 0, []
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise FormulaError(f"unexpected character {text[pos]!r}")
        pos = m.end()
        if m.lastgroup != "ws":
            out.append((m.lastgroup, m.group()))
    out.append(("end", ""))
    return out


class _Parser:
    def __init__(self, text):
        self.toks, self.i = tokenize(text), 0

    def word(self):
        kind, val = self.toks[self.i]
        return val.upper() if kind == "word" else None

    def op(self):
        kind, val = self.toks[self.i]
        return val if kind == "op" else None

    def take(self):
        self.i += 1
        return self.toks[self.i - 1]

    def expect(self, want):
        kind, val = self.take()
        if (val.upper() if kind == "word" else val) != want:
            raise FormulaError(f"expected {want}, found {val or 'end of formula'}")

    def parse(self):
        node = self.expr()
        if self.toks[self.i][0] != "end":
            raise FormulaError(f"unexpected {self.toks[self.i][1]!r}")
        return node

    def expr(self):
        node = self.conj()
        while self.word() == "OR":
            self.take()
            node = ("bin", "OR", node, self.conj())
        return node

    def conj(self):
        node = self.neg()
        while self.word() == "AND":
            self.take()
            node = ("bin", "AND", node, self.neg())
        return node

    def neg(self):
        if self.word() == "NOT":
            self.take()
            return ("un", "NOT", self.neg())
        return self.comparison()

    def comparison(self):
        node = self.additive()
        while True:
            if self.op() in ("=", "==", "<>", "!=", "<", ">", "<=", ">="):
                op = {"==": "=", "!=": "<>"}.get(self.op(), self.op())
                self.take()
                node = ("bin", op, node, self.additive())
            elif self.word() == "IN":
                self.take()
                self.expect("(")
                node = ("in", node, self.args(")"))
            else:
                return node

    def additive(self):
        node = self.term()
        while self.op() in ("+", "-"):
            op = self.take()[1]
            node = ("bin", op, node, self.term())
        return node

    def term(self):
        node = self.unary()
        while self.op() in ("*", "/", "%"):
            op = self.take()[1]
            node = ("bin", op, node, self.unary())
        return node

    def unary(self):
        if self.op() in ("-", "+"):
            op = self.take()[1]
            node = self.unary()
            return ("un", "-", node) if op == "-" else node
        return self.power()

    def power(self):
        node = self.atom()
        if self.op() == "^":
            self.take()
            return ("bin", "^", node, self.unary())
        return node

    def args(self, close):
        out = []
        if self.op() == close:
            self.take()
            return out
        while True:
            out.append(self.expr())
            if self.op() != ",":
                break
            self.take()
        self.expect(close)
        return out

    def atom(self):
        kind, val = self.take()
        if kind == "num":
            return ("num", val)
        if kind == "str":
            return ("str", val[1:-1].replace(val[0] * 2, val[0]))
        if kind == "date":
            return ("date", val[1:-1].strip())
        if kind == "ref":
            parts = re.findall(r"\[(?:[^\]]|\]\])*\]", val)
            if len(parts) == 2:
                if parts[0] == "[Parameters]":
                    return ("param", parts[1])
                raise FormulaError("field from another data source (data blending)")
            return ("field", parts[0])
        if val == "(":
            node = self.expr()
            self.expect(")")
            return node
        if val == "{":
            return self.lod()
        if kind == "word":
            w = val.upper()
            if w == "IF":
                return self.if_()
            if w == "CASE":
                return self.case()
            if w in ("TRUE", "FALSE") and self.op() != "(":
                return ("bool", w == "TRUE")
            if w == "NULL":
                return ("null",)
            if w not in _RESERVED and self.op() == "(":
                self.take()
                return ("call", w, self.args(")"))
        raise FormulaError(f"unexpected {val or 'end of formula'!r}")

    def if_(self):
        arms, other = [], None
        cond = self.expr()
        self.expect("THEN")
        arms.append((cond, self.expr()))
        while self.word() == "ELSEIF":
            self.take()
            cond = self.expr()
            self.expect("THEN")
            arms.append((cond, self.expr()))
        if self.word() == "ELSE":
            self.take()
            other = self.expr()
        self.expect("END")
        return ("if", arms, other)

    def case(self):
        subject, arms, other = self.expr(), [], None
        while self.word() == "WHEN":
            self.take()
            match = self.expr()
            self.expect("THEN")
            arms.append((match, self.expr()))
        if self.word() == "ELSE":
            self.take()
            other = self.expr()
        self.expect("END")
        return ("case", subject, arms, other)

    def lod(self):
        kind = "FIXED"
        dims = []
        if self.word() in ("FIXED", "INCLUDE", "EXCLUDE"):
            kind = self.take()[1].upper()
            while self.op() != ":":
                dims.append(self.additive())
                if self.op() == ",":
                    self.take()
                elif self.op() != ":":
                    raise FormulaError("bad level-of-detail dimension list")
            self.expect(":")
        body = self.expr()
        self.expect("}")
        return ("lod", kind, dims, body)


def parse(text):
    return _Parser(text).parse()


def children(node):
    """Direct sub-expressions of a node."""
    kind = node[0]
    if kind == "un":
        return [node[2]]
    if kind == "bin":
        return [node[2], node[3]]
    if kind == "in":
        return [node[1], *node[2]]
    if kind == "call":
        return list(node[2])
    if kind == "if":
        return [x for arm in node[1] for x in arm] + ([node[2]] if node[2] else [])
    if kind == "case":
        return [node[1]] + [x for arm in node[2] for x in arm] + ([node[3]] if node[3] else [])
    if kind == "lod":
        return [*node[2], node[3]]
    return []


def walk(node):
    yield node
    for child in children(node):
        yield from walk(child)


def rebuild(node, fn):
    """Copy a node with fn applied to each direct sub-expression."""
    kind = node[0]
    if kind == "un":
        return ("un", node[1], fn(node[2]))
    if kind == "bin":
        return ("bin", node[1], fn(node[2]), fn(node[3]))
    if kind == "in":
        return ("in", fn(node[1]), [fn(x) for x in node[2]])
    if kind == "call":
        return ("call", node[1], [fn(x) for x in node[2]])
    if kind == "if":
        return ("if", [(fn(c), fn(v)) for c, v in node[1]], fn(node[2]) if node[2] else None)
    if kind == "case":
        return ("case", fn(node[1]), [(fn(m), fn(v)) for m, v in node[2]],
                fn(node[3]) if node[3] else None)
    if kind == "lod":
        return ("lod", node[1], [fn(d) for d in node[2]], fn(node[3]))
    return node
