"""A bounded interpreter for a subset of the .scad solid-script language, written from the public language description.

It never evaluates Python, never touches the file system and never falls back silently: anything it does not support is
refused with a reason. Work is bounded (source size, tokens, steps, loop iterations, solids, nesting).

Supported: numbers, booleans, strings, vectors, ranges, list comprehensions, the usual operators, user functions and
modules (default and named arguments, children()), for / if / let, include and use (from a bundle of files, see below),
cube sphere cylinder, circle square polygon, translate rotate scale mirror multmatrix color, union difference
intersection, hull (2D, and 3D for upright cylinders of one height), offset, linear_extrude, rotate_extrude.
Several files travel together as a bundle: a first line `//@nerikone-bundle` followed by JSON {"main": name, "files": {name: source}}.
"""
import json
import math
import os
import random
import re
import time
import unicodedata

import smlibpy as sm


class ScadError(ValueError):
    pass


MAX_SOURCE = 100_000      # bytes per file
MAX_BUNDLE = 1_000_000
MAX_FILES = 50
MAX_TOKENS = 60_000
MAX_STEPS = 600_000       # expression / statement evaluations
MAX_LOOPS = 20_000        # loop iterations in all
MAX_SOLIDS = 1200
MAX_SECONDS = 120.0       # wall-clock time for one import
MAX_LIST = 100_000
MAX_STRING = 100_000
MAX_DEPTH = 48
BUNDLE_MAGIC = "//@nerikone-bundle"

_TOKEN = re.compile(r'''\s+|//[^\n]*|/\*[\s\S]*?\*/|(?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)|(?P<id>[A-Za-z_$][A-Za-z0-9_$]*)|(?P<str>"(?:[^"\\\n]|\\.)*")|(?P<op>==|!=|<=|>=|&&|\|\||\*\*|[-+*/%^!<>=?:;,.()\[\]{}#])''', re.ASCII)
_PATH = re.compile(r'\s*<([^>\n]*)>')


def tokenize(source):
    if len(source) > MAX_SOURCE:
        raise ScadError("SCAD source exceeds 100 KB")
    out, pos, n = [], 0, len(source)
    while pos < n:
        m = _TOKEN.match(source, pos)
        if not m:
            raise ScadError(f"invalid syntax at offset {pos}")
        pos = m.end()
        if m.lastgroup == "num":
            out.append(("num", float(m.group())))
        elif m.lastgroup == "id":
            out.append(("id", m.group()))
            if m.group() in ("include", "use"):
                p = _PATH.match(source, pos)
                if p:
                    out.append(("path", p.group(1).strip()))
                    pos = p.end()
        elif m.lastgroup == "str":
            try:
                out.append(("str", json.loads(m.group())))
            except ValueError:
                raise ScadError("bad string") from None
        elif m.lastgroup == "op":
            out.append(("op", m.group()))
        if len(out) > MAX_TOKENS:
            raise ScadError("too many tokens")
    out.append(("end", ""))
    return out


# ---------------------------------------------------------------- parser (source -> tuples)

class Parser:
    def __init__(self, source):
        self.t = tokenize(source)
        self.i = 0
        self.depth = 0

    def peek(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)]

    def next(self):
        v = self.t[self.i]
        self.i += 1
        return v

    def is_op(self, v, k=0):
        t = self.peek(k)
        return t[0] == "op" and t[1] == v

    def is_id(self, v, k=0):
        t = self.peek(k)
        return t[0] == "id" and t[1] == v

    def eat_op(self, v):
        if self.is_op(v):
            self.i += 1
            return True
        return False

    def need(self, v):
        if not self.eat_op(v):
            raise ScadError(f"expected {v!r}, got {self.peek()[1]!r}")

    def ident(self):
        t = self.next()
        if t[0] != "id":
            raise ScadError(f"expected a name, got {t[1]!r}")
        return t[1]

    def nest(self):
        self.depth += 1
        if self.depth > MAX_DEPTH * 2:
            raise ScadError("nesting limit exceeded")

    # ---- expressions
    def expr(self):
        self.nest()
        try:
            return self.ternary()
        finally:
            self.depth -= 1

    def ternary(self):
        c = self.binary(0)
        if self.eat_op("?"):
            a = self.expr()
            self.need(":")
            b = self.expr()
            return ("cond", c, a, b)
        return c

    LEVELS = [("||",), ("&&",), ("==", "!="), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%")]

    def binary(self, lvl):
        if lvl == len(self.LEVELS):
            return self.unary()
        left = self.binary(lvl + 1)
        while self.peek()[0] == "op" and self.peek()[1] in self.LEVELS[lvl]:
            op = self.next()[1]
            left = ("bin", op, left, self.binary(lvl + 1))
        return left

    def unary(self):
        if self.peek()[0] == "op" and self.peek()[1] in ("!", "-", "+"):
            op = self.next()[1]
            self.nest()
            try:
                return ("un", op, self.unary())
            finally:
                self.depth -= 1
        return self.power()

    def power(self):
        base = self.postfix()
        if self.peek()[0] == "op" and self.peek()[1] in ("^", "**"):
            self.next()
            return ("bin", "^", base, self.unary())
        return base

    def postfix(self):
        e = self.primary()
        while True:
            if self.is_op("("):
                e = ("call", e[1], self.call_args()) if e[0] == "var" else ("callv", e, self.call_args())
            elif self.is_op("["):
                self.next()
                idx = self.expr()
                self.need("]")
                e = ("index", e, idx)
            elif self.is_op(".") and self.peek(1)[0] == "id":
                self.next()
                e = ("member", e, self.next()[1])
            else:
                return e

    def call_args(self):
        self.need("(")
        args = []
        if not self.eat_op(")"):
            while True:
                if self.peek()[0] == "id" and self.is_op("=", 1):
                    name = self.next()[1]
                    self.next()
                    args.append((name, self.expr()))
                else:
                    args.append((None, self.expr()))
                if self.eat_op(")"):
                    break
                self.need(",")
        return args

    def primary(self):
        t = self.next()
        if t[0] == "num":
            return ("const", t[1])
        if t[0] == "str":
            return ("const", t[1])
        if t[0] == "id":
            if t[1] == "true":
                return ("const", True)
            if t[1] == "false":
                return ("const", False)
            if t[1] == "undef":
                return ("const", None)
            if t[1] == "let" and self.is_op("("):
                binds = self.assigns()
                return ("let", binds, self.expr())
            if t[1] == "function" and self.is_op("("):  # a function literal: function (x) x * 2
                params = self.params()
                return ("fnlit", params, self.expr())
            return ("var", t[1])
        if t == ("op", "("):
            e = self.expr()
            self.need(")")
            return e
        if t == ("op", "["):
            return self.list_literal()
        raise ScadError(f"unexpected {t[1]!r}")

    def assigns(self):
        self.need("(")
        out = []
        if not self.eat_op(")"):
            while True:
                name = self.ident()
                self.need("=")
                out.append((name, self.expr()))
                if self.eat_op(")"):
                    break
                self.need(",")
        return out

    def list_literal(self):
        if self.eat_op("]"):
            return ("list", [])
        first = self.list_elem()
        if self.is_op(":") and not isinstance(first, tuple) or (self.is_op(":") and first[0] not in ("lcfor", "lcif", "lclet", "each")):
            self.next()
            second = self.expr()
            if self.eat_op(":"):
                third = self.expr()
                self.need("]")
                return ("range", first, second, third)  # start : step : end
            self.need("]")
            return ("range", first, None, second)
        items = [first]
        while self.eat_op(","):
            if self.is_op("]"):
                break
            items.append(self.list_elem())
        self.need("]")
        return ("list", items)

    def list_elem(self):
        self.nest()
        try:
            if self.is_id("for") and self.is_op("(", 1):
                self.next()
                binds = self.assigns()
                return ("lcfor", binds, self.list_elem())
            if self.is_id("if") and self.is_op("(", 1):
                self.next()
                self.need("(")
                cond = self.expr()
                self.need(")")
                yes = self.list_elem()
                no = None
                if self.is_id("else"):
                    self.next()
                    no = self.list_elem()
                return ("lcif", cond, yes, no)
            if self.is_id("let") and self.is_op("(", 1):
                self.next()
                binds = self.assigns()
                return ("lclet", binds, self.list_elem())
            if self.is_id("each"):
                self.next()
                return ("each", self.expr())
            return self.expr()
        finally:
            self.depth -= 1

    # ---- statements
    def params(self):
        self.need("(")
        out = []
        if not self.eat_op(")"):
            while True:
                name = self.ident()
                default = self.expr() if self.eat_op("=") else None
                out.append((name, default))
                if self.eat_op(")"):
                    break
                self.need(",")
        return out

    def program(self):
        out = []
        while self.peek()[0] != "end":
            if self.is_op("}"):
                raise ScadError("unexpected }")
            out.append(self.stmt())
        return out

    def stmt(self):
        self.nest()
        try:
            return self._stmt()
        finally:
            self.depth -= 1

    def _stmt(self):
        t = self.peek()
        if t == ("op", ";"):
            self.next()
            return ("empty",)
        if t == ("op", "{"):
            self.next()
            body = []
            while not self.is_op("}"):
                if self.peek()[0] == "end":
                    raise ScadError("unclosed block")
                body.append(self.stmt())
            self.next()
            return ("block", body)
        if t[0] == "op" and t[1] in ("*", "!", "#", "%"):
            # * disables; % is background (drawn see-through in a preview, never part of the result); # only highlights;
            # ! renders this alone (the rest of the script is ignored)
            self.next()
            s = self.stmt()
            return ("empty",) if t[1] in ("*", "%") else ("root", s) if t[1] == "!" else s
        if t[0] != "id":
            raise ScadError(f"unexpected {t[1]!r}")
        name = t[1]
        if name == "module":
            self.next()
            mname = self.ident()
            params = self.params()
            return ("module", mname, params, self.stmt())
        if name == "function":
            self.next()
            fname = self.ident()
            params = self.params()
            self.need("=")
            body = self.expr()
            self.need(";")
            return ("function", fname, params, body)
        if name in ("include", "use"):
            self.next()
            p = self.next()
            if p[0] != "path":
                raise ScadError(f"{name} needs <file>")
            self.eat_op(";")
            return (name, p[1])
        if name in ("for", "intersection_for") and self.is_op("(", 1):
            self.next()
            binds = self.assigns()
            return ("for", binds, self.stmt(), name == "intersection_for")
        if name == "if" and self.is_op("(", 1):
            self.next()
            self.need("(")
            cond = self.expr()
            self.need(")")
            yes = self.stmt()
            no = None
            if self.is_id("else"):
                self.next()
                no = self.stmt()
            return ("if", cond, yes, no)
        if name == "let" and self.is_op("(", 1):
            self.next()
            binds = self.assigns()
            return ("letstmt", binds, self.stmt())
        if self.is_op("=", 1):
            self.next()
            self.next()
            value = self.expr()
            self.need(";")
            return ("assign", name, value)
        self.next()
        args = self.call_args()
        child = self.stmt()
        return ("inst", name, args, child)


# ---------------------------------------------------------------- values and expressions

class Range:
    pass


class FnVal:
    """A function literal's value: parameters, body and the scope it was made in."""
    __slots__ = ("params", "body", "scope")

    def __init__(self, params, body, scope):
        self.params, self.body, self.scope = params, body, scope


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) or isinstance(v, bool)


def truth(v):
    if v is None or v is False:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, (str, list)):
        return len(v) > 0
    return True


def vec_op(op, a, b):
    if isinstance(a, list) and isinstance(b, list):
        if op in ("+", "-"):
            if len(a) != len(b):
                return None
            return [vec_op(op, x, y) for x, y in zip(a, b)]
        if op == "*":
            if a and b and all(is_num(x) for x in a) and all(is_num(y) for y in b):
                if len(a) != len(b):
                    return None
                return sum(x * y for x, y in zip(a, b))
            if a and all(isinstance(r, list) for r in a):  # matrix * vector / matrix
                if b and all(is_num(y) for y in b):
                    return [vec_op("*", r, b) for r in a]
                cols = list(zip(*b))
                return [[vec_op("*", r, list(c)) for c in cols] for r in a]
            return None
    if isinstance(a, list) and is_num(b):
        return [bin_op(op, x, b) for x in a] if op in ("*", "/", "+", "-") else None
    if is_num(a) and isinstance(b, list):
        return [bin_op(op, a, y) for y in b] if op in ("*", "+", "-") else None
    return None


def bin_op(op, a, b):
    if op == "&&":
        return truth(a) and truth(b)
    if op == "||":
        return truth(a) or truth(b)
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if isinstance(a, (list,)) or isinstance(b, (list,)):
        return vec_op(op, a, b)
    if op in ("<", ">", "<=", ">="):
        if (is_num(a) and is_num(b)) or (isinstance(a, str) and isinstance(b, str)):
            return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        return False
    if not (is_num(a) and is_num(b)):
        if op == "+" and isinstance(a, str) and isinstance(b, str):
            return _bounded_str(a + b)
        return None
    a, b = float(a), float(b)
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        if b == 0:
            return math.nan if a == 0 else math.copysign(math.inf, a) * (1 if math.copysign(1, b) > 0 else -1)
        return a / b
    if op == "%":
        if b == 0:
            return math.nan
        return math.fmod(a, b)
    if op == "^":
        if abs(a) > 1e6 or abs(b) > 64:
            raise ScadError("exponent exceeds limit")
        try:
            r = a ** b
        except (ZeroDivisionError, OverflowError):
            raise ScadError("invalid power") from None
        if isinstance(r, complex):
            return None
        return r
    return None


def _deg(f):
    return lambda x: f(math.radians(x))


def _num1(f):
    def g(x):
        if not is_num(x):
            return None
        try:
            return f(float(x))
        except (ValueError, OverflowError):
            raise ScadError("math domain error") from None
    return g


def _minmax(f):
    def g(*a):
        vals = a[0] if len(a) == 1 and isinstance(a[0], list) else list(a)
        if not vals or not all(is_num(v) for v in vals):
            return None
        return f(float(v) for v in vals)
    return g


def _round(x):
    return float(math.floor(x + 0.5)) if x >= 0 else -float(math.floor(-x + 0.5))


def _len(x):
    return float(len(x)) if isinstance(x, (list, str)) else None


def _concat(*a):
    out = []
    for x in a:
        out.extend(x) if isinstance(x, list) else out.append(x)
    if len(out) > MAX_LIST:
        raise ScadError("list too long")
    return out


def _bounded_str(s):
    if len(s) > MAX_STRING:
        raise ScadError("string too long")
    return s


def _fmt(v):
    if isinstance(v, float):
        return str(int(v)) if v == int(v) and abs(v) < 1e15 else f"{v:.6g}"
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "undef"
    if isinstance(v, list):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    return str(v)


def _norm(v):
    return math.sqrt(sum(float(x) ** 2 for x in v)) if isinstance(v, list) and all(is_num(x) for x in v) else None


def _cross(a, b):
    if isinstance(a, list) and isinstance(b, list) and len(a) == 3 == len(b):
        return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
    return None


def _search(needle, haystack, *rest):
    """search(x, list): the indices where x occurs (first match; lists of needles give lists)."""
    if not isinstance(haystack, (list, str)):
        return []

    def find(x):
        for i, h in enumerate(haystack):
            if h == x or (is_num(h) and is_num(x) and float(h) == float(x)):
                return [float(i)]
        return []
    if isinstance(needle, str) and isinstance(haystack, str):
        return [float(haystack.index(c)) for c in needle if c in haystack]
    if isinstance(needle, list):
        return [(find(x)[0] if find(x) else []) for x in needle]
    return find(needle)


def _rands(lo, hi, n, seed=None):
    """Random numbers. Without a seed the same seed is used every time: the import has to rebuild the same shape."""
    if not (is_num(lo) and is_num(hi) and is_num(n)) or (seed is not None and not is_num(seed)):
        return None
    n = int(n)
    if n < 0 or n > MAX_LIST:
        raise ScadError("rands: count out of range")
    r = random.Random(float(seed) if seed is not None else 0.0)
    return [r.uniform(float(lo), float(hi)) for _ in range(n)]


def _chr(*a):
    out = []
    for x in a:
        for v in (x if isinstance(x, list) else [x]):
            if not is_num(v) or not 0 < v < 0x110000:
                return None
            out.append(chr(int(v)))
    return _bounded_str("".join(out))


def _lookup(key, table):
    if not (isinstance(table, list) and table and is_num(key)):
        return None
    rows = sorted((float(r[0]), float(r[1])) for r in table)
    if key <= rows[0][0]:
        return rows[0][1]
    for (x0, y0), (x1, y1) in zip(rows, rows[1:]):
        if key <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (key - x0) / (x1 - x0)
    return rows[-1][1]


FUNCS = {
    "search": _search, "lookup": _lookup,
    "sin": _num1(_deg(math.sin)), "cos": _num1(_deg(math.cos)), "tan": _num1(_deg(math.tan)),
    "asin": _num1(lambda x: math.degrees(math.asin(x))), "acos": _num1(lambda x: math.degrees(math.acos(x))),
    "atan": _num1(lambda x: math.degrees(math.atan(x))),
    "atan2": lambda y, x: math.degrees(math.atan2(y, x)) if is_num(x) and is_num(y) else None,
    "sqrt": _num1(math.sqrt), "abs": _num1(abs), "floor": _num1(lambda x: float(math.floor(x))), "ceil": _num1(lambda x: float(math.ceil(x))),
    "round": _num1(_round), "exp": _num1(math.exp), "ln": _num1(math.log), "log": _num1(math.log10),
    "sign": _num1(lambda x: float((x > 0) - (x < 0))), "pow": lambda a, b: bin_op("^", a, b),
    "min": _minmax(min), "max": _minmax(max), "len": _len, "concat": _concat, "norm": _norm, "cross": _cross,
    "str": lambda *a: _bounded_str("".join(x if isinstance(x, str) else _fmt(x) for x in a)),
    "is_num": lambda x: is_num(x) and not isinstance(x, bool), "is_list": lambda x: isinstance(x, list),
    "is_string": lambda x: isinstance(x, str), "is_bool": lambda x: isinstance(x, bool), "is_undef": lambda x: x is None,
    "rands": lambda *a: _rands(*a), "chr": lambda *a: _chr(*a), "ord": lambda c: float(ord(c)) if isinstance(c, str) and len(c) == 1 else None,
}


class Scope:
    def __init__(self, parent=None):
        self.vars = {}
        self.defs = {}       # ("m" | "f", name) -> (params, body, closure scope)
        self.parent = parent
        self.children = None  # (child statements, caller scope) inside a module body

    def get(self, name):
        s = self
        while s is not None:
            if name in s.vars:
                return s.vars[name]
            s = s.parent
        if name == "PI":
            return math.pi
        return None

    def find_def(self, kind, name):
        s = self
        while s is not None:
            if (kind, name) in s.defs:
                return s.defs[(kind, name)]
            s = s.parent
        return None

    def find_children(self):
        s = self
        while s is not None:
            if s.children is not None:
                return s.children
            s = s.parent
        return None


# ---------------------------------------------------------------- geometry

def hull3d(points):
    """Triangles (index triples, outward, counter-clockwise) of the convex hull of 3D points: an incremental construction."""
    pts = []
    seen = set()
    for q in points:
        key = (round(q[0], 7), round(q[1], 7), round(q[2], 7))
        if key not in seen:
            seen.add(key)
            pts.append(key)
    # a tiny fixed pseudo-random nudge (1e-9 of the size) keeps points out of exact coplanarity, so the hull is closed and simplicial
    big = max((max(abs(c) for c in q) for q in pts), default=1.0) or 1.0
    state = 12345
    nudged = []
    for q in pts:
        v = []
        for c in q:
            state = (state * 1103515245 + 12345) & 0x7FFFFFFF
            v.append(c + ((state / 0x7FFFFFFF) - 0.5) * 2e-9 * big)
        nudged.append(tuple(v))
    pts = nudged
    if len(pts) < 4:
        raise ScadError("hull: needs a solid shape")
    if len(pts) > 4000:
        raise ScadError("hull: too many points")

    def sub(a, b):
        return (a[0] - b[0], a[1] - b[1], a[2] - b[2])

    def cross(a, b):
        return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
    size = max(max(abs(c) for c in q) for q in pts) or 1.0
    eps = 1e-9 * size * size
    # a first tetrahedron that is not flat
    i0 = 0
    i1 = max(range(len(pts)), key=lambda i: sum(c * c for c in sub(pts[i], pts[i0])))
    if sum(c * c for c in sub(pts[i1], pts[i0])) < eps:
        raise ScadError("hull: the shapes are a single point")
    d01 = sub(pts[i1], pts[i0])
    i2 = max(range(len(pts)), key=lambda i: sum(c * c for c in cross(d01, sub(pts[i], pts[i0]))))
    n012 = cross(d01, sub(pts[i2], pts[i0]))
    if dot(n012, n012) < eps * size:
        raise ScadError("hull: the shapes lie on a line")
    i3 = max(range(len(pts)), key=lambda i: abs(dot(n012, sub(pts[i], pts[i0]))))
    if abs(dot(n012, sub(pts[i3], pts[i0]))) < eps * size:
        raise ScadError("hull: the shapes are flat (no volume)")
    faces = []

    def add(a, b, c, inside):
        n = cross(sub(pts[b], pts[a]), sub(pts[c], pts[a]))
        faces.append((a, c, b) if dot(n, sub(inside, pts[a])) > 0 else (a, b, c))
    centre = tuple(sum(pts[i][k] for i in (i0, i1, i2, i3)) / 4 for k in range(3))
    for tri in ((i0, i1, i2), (i0, i1, i3), (i0, i2, i3), (i1, i2, i3)):
        add(*tri, centre)
    for pi, q in enumerate(pts):
        if pi in (i0, i1, i2, i3):
            continue
        visible = []
        for f in faces:
            n = cross(sub(pts[f[1]], pts[f[0]]), sub(pts[f[2]], pts[f[0]]))
            ln = math.sqrt(dot(n, n))
            if ln > 0 and dot(n, sub(q, pts[f[0]])) > 1e-12 * size * ln:  # distance above the plane, not area times distance
                visible.append(f)
        if not visible:
            continue
        edges = {}
        for f in visible:
            for a, b in ((f[0], f[1]), (f[1], f[2]), (f[2], f[0])):
                edges[(a, b)] = True
        horizon = [(a, b) for (a, b) in edges if (b, a) not in edges]
        faces = [f for f in faces if f not in visible]
        for a, b in horizon:
            faces.append((a, b, pi))
    used = sorted({i for f in faces for i in f})
    index = {old: new for new, old in enumerate(used)}
    return [pts[i] for i in used], [(index[a], index[b], index[c]) for a, b, c in faces]


# ---------------------------------------------------------------- text(): a small built-in font
# Our own 5 x 7 pixel letters (capitals, digits, punctuation; lower case draws as capitals). Rows run top to bottom.
_F = {}
for _k, _v in {
    "A": ".###. #...# #...# ##### #...# #...# #...#", "B": "####. #...# #...# ####. #...# #...# ####.",
    "C": ".#### #.... #.... #.... #.... #.... .####", "D": "####. #...# #...# #...# #...# #...# ####.",
    "E": "##### #.... #.... ####. #.... #.... #####", "F": "##### #.... #.... ####. #.... #.... #....",
    "G": ".#### #.... #.... #.### #...# #...# .###.", "H": "#...# #...# #...# ##### #...# #...# #...#",
    "I": "##### ..#.. ..#.. ..#.. ..#.. ..#.. #####", "J": "..### ...#. ...#. ...#. ...#. #..#. .##..",
    "K": "#...# #..#. #.#.. ##... #.#.. #..#. #...#", "L": "#.... #.... #.... #.... #.... #.... #####",
    "M": "#...# ##.## #.#.# #.#.# #...# #...# #...#", "N": "#...# ##..# #.#.# #..## #...# #...# #...#",
    "O": ".###. #...# #...# #...# #...# #...# .###.", "P": "####. #...# #...# ####. #.... #.... #....",
    "Q": ".###. #...# #...# #...# #.#.# #..#. .##.#", "R": "####. #...# #...# ####. #.#.. #..#. #...#",
    "S": ".#### #.... #.... .###. ....# ....# ####.", "T": "##### ..#.. ..#.. ..#.. ..#.. ..#.. ..#..",
    "U": "#...# #...# #...# #...# #...# #...# .###.", "V": "#...# #...# #...# #...# #...# .#.#. ..#..",
    "W": "#...# #...# #...# #.#.# #.#.# ##.## #...#", "X": "#...# #...# .#.#. ..#.. .#.#. #...# #...#",
    "Y": "#...# #...# .#.#. ..#.. ..#.. ..#.. ..#..", "Z": "##### ....# ...#. ..#.. .#... #.... #####",
    "0": ".###. #...# #..## #.#.# ##..# #...# .###.", "1": "..#.. .##.. ..#.. ..#.. ..#.. ..#.. .###.",
    "2": ".###. #...# ....# ...#. ..#.. .#... #####", "3": "####. ....# ....# .###. ....# ....# ####.",
    "4": "...#. ..##. .#.#. #..#. ##### ...#. ...#.", "5": "##### #.... ####. ....# ....# #...# .###.",
    "6": "..##. .#... #.... ####. #...# #...# .###.", "7": "##### ....# ...#. ..#.. .#... .#... .#...",
    "8": ".###. #...# #...# .###. #...# #...# .###.", "9": ".###. #...# #...# .#### ....# ...#. .##..",
    ".": "..... ..... ..... ..... ..... ..... ..#..", ",": "..... ..... ..... ..... ..#.. ..#.. .#...",
    "-": "..... ..... ..... ##### ..... ..... .....", "_": "..... ..... ..... ..... ..... ..... #####",
    "+": "..... ..... ..#.. ##### ..#.. ..... .....", "=": "..... ..... ##### ..... ##### ..... .....",
    "!": "..#.. ..#.. ..#.. ..#.. ..#.. ..... ..#..", "?": ".###. #...# ....# ...#. ..#.. ..... ..#..",
    ":": "..... ..#.. ..... ..... ..#.. ..... .....", ";": "..... ..#.. ..... ..... ..#.. ..#.. .#...",
    "/": "....# ....# ...#. ..#.. .#... #.... #....", "\\": "#.... #.... .#... ..#.. ...#. ....# ....#",
    "(": "...#. ..#.. .#... .#... .#... ..#.. ...#.", ")": ".#... ..#.. ...#. ...#. ...#. ..#.. .#...",
    "[": ".###. .#... .#... .#... .#... .#... .###.", "]": ".###. ...#. ...#. ...#. ...#. ...#. .###.",
    "{": "..##. ..#.. ..#.. .#... ..#.. ..#.. ..##.", "}": ".##.. ..#.. ..#.. ...#. ..#.. ..#.. .##..",
    "<": "...#. ..#.. .#... #.... .#... ..#.. ...#.", ">": ".#... ..#.. ...#. ....# ...#. ..#.. .#...",
    "*": "..... #.#.# .###. ..#.. .###. #.#.# .....", "#": "..... .#.#. ##### .#.#. ##### .#.#. .....",
    "'": "..#.. ..#.. ..... ..... ..... ..... .....", '"': ".#.#. .#.#. ..... ..... ..... ..... .....",
    "%": "##..# ##..# ...#. ..#.. .#... #..## #..##", "&": ".##.. #..#. #.#.. .#... #.#.# #..#. .##.#",
    "@": ".###. #...# #.### #.#.# #.### #.... .###.", "$": "..#.. .#### #.#.. .###. ..#.# ####. ..#..",
    "|": "..#.. ..#.. ..#.. ..#.. ..#.. ..#.. ..#..", "~": "..... ..... .#... #.#.# ...#. ..... .....",
    "^": "..#.. .#.#. #...# ..... ..... ..... .....", "`": ".#... ..#.. ..... ..... ..... ..... .....",
    " ": ". . . . . . .",
}.items():
    _F[_k] = _v.split()
_GLYPH_LOOPS = {}


def _glyph_loops(ch):
    """The outline loops (lists of corners, y up, in cell units) of one letter: [(outer, [holes])...]."""
    if ch in _GLYPH_LOOPS:
        return _GLYPH_LOOPS[ch]
    rows = _F.get(ch.upper()) or _F["?"]
    cells = {(x, 6 - r) for r, row in enumerate(rows) for x, c in enumerate(row) if c == "#"}
    # two squares meeting only at a corner would split the letter: fill in the outer one of the two squares between them
    for _ in range(12):
        fixed = False
        for (x, y) in sorted(cells):
            for dx in (1, -1):
                if (x + dx, y + 1) in cells and (x + dx, y) not in cells and (x, y + 1) not in cells:
                    fill = max(((x + dx, y), (x, y + 1)), key=lambda c: (c[0] - 2) ** 2 + (c[1] - 3) ** 2)
                    cells.add(fill)
                    fixed = True
        if not fixed:
            break
    edges = {}

    def add(a, b):
        if a in edges.get(b, ()):  # the neighbouring cell's opposite edge cancels it
            edges[b].remove(a)
        else:
            edges.setdefault(a, []).append(b)
    for x, y in sorted(cells):
        add((x, y), (x + 1, y)); add((x + 1, y), (x + 1, y + 1)); add((x + 1, y + 1), (x, y + 1)); add((x, y + 1), (x, y))
    loops = []
    while True:
        start = next(((a, bs[0]) for a, bs in edges.items() if bs), None)
        if not start:
            break
        a, b = start
        edges[a].remove(b)
        loop = [a]
        while b != loop[0]:
            loop.append(b)
            dx, dy = b[0] - a[0], b[1] - a[1]
            outs = edges.get(b, [])
            # turn right first, then straight, then left: a corner touch splits into two shapes
            pref = {(dy, -dx): 0, (dx, dy): 1, (-dy, dx): 2}
            nxt = min(outs, key=lambda o: pref.get((o[0] - b[0], o[1] - b[1]), 3))
            edges[b].remove(nxt)
            a, b = b, nxt
        # drop corners that lie on a straight run
        clean = [q for i, q in enumerate(loop) if (q[0] - loop[i - 1][0]) * (loop[(i + 1) % len(loop)][1] - q[1]) != (q[1] - loop[i - 1][1]) * (loop[(i + 1) % len(loop)][0] - q[0])]
        loops.append(clean)

    def area(lp):
        return sum(lp[i][0] * lp[(i + 1) % len(lp)][1] - lp[(i + 1) % len(lp)][0] * lp[i][1] for i in range(len(lp))) / 2

    def inside(pt, lp):
        n, c = len(lp), False
        for i in range(n):
            (x1, y1), (x2, y2) = lp[i], lp[(i + 1) % n]
            if (y1 > pt[1]) != (y2 > pt[1]) and pt[0] < (x2 - x1) * (pt[1] - y1) / (y2 - y1) + x1:
                c = not c
        return c
    outers = [[lp, []] for lp in loops if area(lp) > 0]
    for lp in loops:
        if area(lp) < 0:
            mid = ((lp[0][0] + lp[1][0]) / 2 + 1e-3, (lp[0][1] + lp[1][1]) / 2 + 1e-3)
            for o in outers:
                if inside(mid, o[0]):
                    o[1].append(lp)
                    break
    _GLYPH_LOOPS[ch] = [(o, h) for o, h in outers]
    return _GLYPH_LOOPS[ch]


def _is_circle(sk):
    """(radius, centre) when a sketch is one whole circle, else None."""
    try:
        edges = list(sk.edges())
        if len(edges) != 1 or edges[0].geom_type != "circle":
            return None
        bb = sk.bbox()
        lo, hi = list(bb.min), list(bb.max)
        return ((hi[0] - lo[0]) / 2, ((hi[0] + lo[0]) / 2, (hi[1] + lo[1]) / 2))
    except Exception:
        return None


def _corners(g):
    pts = []
    for v in g.shape.vertices():
        p = tuple(float(c) for c in (list(v.center()) if hasattr(v, "center") else list(v)))
        if p not in pts:
            pts.append(p)
    return pts


def _mesh_points(g):
    m = _guard(lambda: g.shape.mesh(), "minkowski")
    pts = sorted({tuple(round(float(c), 9) for c in v) for v in m.vertices.tolist()})
    return pts


def _prism(part):
    """(footprint sketch, z0, z1) when a part is a straight-sided prism standing on the XY plane, else None."""
    try:
        if any(f.geom_type != "plane" for f in part.faces()):
            return None
        bb = part.bbox()
        z0, z1 = list(bb.min)[2], list(bb.max)[2]
        h = z1 - z0
        if h < 1e-9:
            return None
        cuts = [part.section(sm.Plane((0, 0, z0 + h * t), (1, 0, 0), (0, 0, 1))) for t in (1e-4, 0.5, 1 - 1e-4)]
        areas = [abs(c.area) for c in cuts]
        if max(areas) - min(areas) > 1e-7 * max(areas) or abs(areas[1] * h - part.volume) > 1e-7 * part.volume:
            return None
        return cuts[1].translate(0, 0, -(z0 + h * 0.5)), z0, z1
    except (sm.ModelingError, ValueError, TypeError, ArithmeticError, AttributeError):
        return None


def _is_convex(g, exact=False):
    """Whether a shape is convex. `exact`: also with flat faces only (so its corners stand for it in a hull); otherwise
    a curved shape counts when its tessellation is convex."""
    try:
        curved = any(f.geom_type != "plane" for f in g.shape.faces()) if g.dim == 3 else any(e.geom_type != "line" for e in g.shape.edges())
        if curved:
            if exact or g.dim == 2:
                return False
            pts = _mesh_points(g)
            verts, tris = hull3d(pts)
            vol = 0.0
            for a_, b_, c_ in tris:
                p, q, r = verts[a_], verts[b_], verts[c_]
                vol += (p[0] * (q[1] * r[2] - q[2] * r[1]) - p[1] * (q[0] * r[2] - q[2] * r[0]) + p[2] * (q[0] * r[1] - q[1] * r[0])) / 6
            return abs(abs(vol) - g.shape.volume) <= 0.03 * abs(vol)
        pts = _corners(g)
        if g.dim == 2:
            area = abs(g.shape.area)
            hx = _hull2d([(x, y) for x, y, _ in pts])
            harea = abs(sum(hx[i][0] * hx[i - 1][1] - hx[i - 1][0] * hx[i][1] for i in range(len(hx)))) / 2
            return abs(area - harea) <= 1e-6 * max(harea, 1e-12)
        verts, tris = hull3d(pts)
        vol = 0.0
        for a_, b_, c_ in tris:
            p, q, r = verts[a_], verts[b_], verts[c_]
            vol += (p[0] * (q[1] * r[2] - q[2] * r[1]) - p[1] * (q[0] * r[2] - q[2] * r[0]) + p[2] * (q[0] * r[1] - q[1] * r[0])) / 6
        return abs(abs(vol) - g.shape.volume) <= 1e-6 * max(abs(vol), 1e-12)
    except (sm.ModelingError, ValueError, TypeError, ArithmeticError, ScadError):
        return False


def _hull2d(pts):
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _shadow(part):
    """The shape's shadow on the XY plane, as sketches: from its tessellation (curved outlines become short lines).
    Each connected patch of upward-facing triangles throws a shadow without overlapping itself; the patches are then
    joined."""
    m = _guard(lambda: part.mesh(), "projection")
    V = [tuple(float(c) for c in v) for v in m.vertices.tolist()]
    T = [tuple(int(i) for i in t) for t in m.triangles.tolist()]
    up = []
    for t in T:
        a, b, c = (V[i] for i in t)
        nz = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if nz > 1e-14:
            up.append(t)
    if not up:
        raise ScadError("projection: the shape throws no shadow")
    # vertices at the same place in x and y (a tessellation repeats them along seams) are one
    key = {i: (round(v[0], 9), round(v[1], 9), round(v[2], 9)) for i, v in enumerate(V)}
    parent = list(range(len(up)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    owner = {}
    for n, t in enumerate(up):
        for i in range(3):
            e = frozenset((key[t[i]], key[t[(i + 1) % 3]]))
            if e in owner:
                parent[find(n)] = find(owner[e])
            else:
                owner[e] = n
    patches = {}
    for n, t in enumerate(up):
        patches.setdefault(find(n), []).append(t)
    shapes = []
    for tris in patches.values():
        count = {}
        for t in tris:
            for i in range(3):
                a, b = key[t[i]], key[t[(i + 1) % 3]]
                if (b, a) in count:
                    count[(b, a)] -= 1
                    if not count[(b, a)]:
                        del count[(b, a)]
                else:
                    count[(a, b)] = count.get((a, b), 0) + 1
        nxt = {}
        for a, b in count:
            nxt.setdefault(a, []).append(b)
        loops = []
        while nxt:
            a = next(iter(nxt))
            loop = [a]
            while True:
                b = nxt[a].pop()
                if not nxt[a]:
                    del nxt[a]
                if b == loop[0]:
                    break
                loop.append(b)
                a = b
                if a not in nxt:
                    break
            pts = []
            for q in loop:
                p = (q[0], q[1])
                if not pts or p != pts[-1]:
                    pts.append(p)
            if len(pts) >= 3:
                loops.append(pts)
        outers = [lp for lp in loops if _area2(lp) > 1e-12]
        holes = [lp for lp in loops if _area2(lp) < -1e-12]
        for o in outers:
            sk = _guard(lambda: sm.Polygon(*o), "projection")
            for h in holes:
                if _inside(h[0], o):
                    try:
                        sk = sk.cut(sm.Polygon(*h))
                    except (sm.ModelingError, ValueError, TypeError, ArithmeticError):
                        pass
            shapes.append(sk)
    acc, apart = shapes[0], []
    for sk in shapes[1:]:
        try:
            acc = acc.fuse(sk)
        except (sm.ModelingError, ValueError, TypeError, ArithmeticError):
            apart.append(sk)
    return [acc] + apart


def _area2(lp):
    return sum(lp[i - 1][0] * lp[i][1] - lp[i][0] * lp[i - 1][1] for i in range(len(lp))) / 2


def _inside(pt, lp):
    c = False
    for i in range(len(lp)):
        (x1, y1), (x2, y2) = lp[i - 1], lp[i]
        if (y1 > pt[1]) != (y2 > pt[1]) and pt[0] < (x2 - x1) * (pt[1] - y1) / (y2 - y1) + x1:
            c = not c
    return c


_CJK_FONTS = None


def cjk_fonts():
    """Fonts with Japanese letters that the machine running the kernel has (looked for once; none in the browser)."""
    global _CJK_FONTS
    if _CJK_FONTS is None:
        _CJK_FONTS = []
        cands = ["/System/Library/Fonts/\u30d2\u30e9\u30ae\u30ce\u89d2\u30b4\u30b7\u30c3\u30af W4.ttc",
                 "/System/Library/Fonts/\u30d2\u30e9\u30ae\u30ce\u89d2\u30b4\u30b7\u30c3\u30af W3.ttc",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
                 "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc", "C:/Windows/Fonts/YuGothM.ttc", "C:/Windows/Fonts/meiryo.ttc"]
        load = getattr(getattr(sm, "font", None), "load_font", None)
        for c in cands:
            for path in (c, unicodedata.normalize("NFD", c)):
                try:
                    if os.path.exists(path):
                        _CJK_FONTS.append(load(path) if load else path)
                        break
                except Exception:  # noqa: BLE001 - an unreadable font is skipped
                    continue
            if _CJK_FONTS:
                break
    return _CJK_FONTS


def _apart(a, b):
    """Whether two shapes' boxes are clearly separated (then no Boolean between them can change either)."""
    try:
        A, B = a.bbox(), b.bbox()
        alo, ahi, blo, bhi = list(A.min), list(A.max), list(B.min), list(B.max)
    except Exception:  # noqa: BLE001 - no box: let the kernel decide
        return False
    size = max(max(h - l for l, h in zip(alo, ahi)), max(h - l for l, h in zip(blo, bhi)), 1e-9)
    gap = 1e-7 * size
    return any(ahi[i] < blo[i] - gap or bhi[i] < alo[i] - gap for i in range(min(len(alo), len(blo))))


def _empty(shape):
    try:
        return not list(shape.faces())
    except Exception:  # noqa: BLE001
        return False


class G:
    """One shape: dim 3 (a Part / Shell) or 2 (a Sketch in the XY plane); `meta` remembers upright cylinders for hull."""
    __slots__ = ("dim", "shape", "meta")

    def __init__(self, dim, shape, meta=None):
        self.dim, self.shape, self.meta = dim, shape, meta


def _guard(fn, what):
    try:
        return fn()
    except ScadError:
        raise
    except (sm.ModelingError, ValueError, TypeError, ArithmeticError) as e:
        raise ScadError(f"{what}: {e}") from None


class Interp:
    def __init__(self, files, main):
        self.files = files
        self.main = main
        self.roots = []      # shapes under a ! modifier: when there are any, they alone are the result
        self.reuse = {}       # (module, arguments, $ variables) -> the shapes it made
        self.settled = set()  # shapes a union left apart (they only touch): not tried again
        self.reuse_hits = 0
        self.steps = 0
        self.loops = 0
        self.solids = 0
        self.depth = 0
        self.file_count = 0
        self.parsed = {}
        self.started = time.monotonic()

    # ---- budgets
    def tick(self, n=1):
        self.steps += n
        if self.steps > MAX_STEPS:
            raise ScadError("the script is too long to evaluate (step limit)")
        if self.steps % 500 == 0:
            self.check_time()

    def check_time(self):
        if time.monotonic() - self.started > MAX_SECONDS:
            raise ScadError(f"the script takes more than {int(MAX_SECONDS)} s to build: simplify it or split it")

    def loop_tick(self):
        self.loops += 1
        if self.loops > MAX_LOOPS:
            raise ScadError("loop iteration limit exceeded")

    def count_solid(self):
        self.solids += 1
        if self.solids > MAX_SOLIDS:
            raise ScadError("too many solids")
        self.check_time()

    # ---- files
    def load(self, name):
        key = name.replace("\\", "/").rsplit("/", 1)[-1]
        if key not in self.files:
            raise ScadError(f"file '{name}' is not part of the import (import the files together)")
        if key not in self.parsed:
            self.file_count += 1
            if self.file_count > MAX_FILES:
                raise ScadError("too many files")
            self.parsed[key] = Parser(self.files[key]).program()
        return self.parsed[key]

    # ---- expressions
    def ev(self, e, sc):
        self.tick()
        k = e[0]
        if k == "const":
            return e[1]
        if k == "var":
            return sc.get(e[1])
        if k == "bin":
            op = e[1]
            if op == "&&":
                return truth(self.ev(e[2], sc)) and truth(self.ev(e[3], sc))
            if op == "||":
                return truth(self.ev(e[2], sc)) or truth(self.ev(e[3], sc))
            return bin_op(op, self.ev(e[2], sc), self.ev(e[3], sc))
        if k == "un":
            v = self.ev(e[2], sc)
            if e[1] == "!":
                return not truth(v)
            if e[1] == "-":
                if is_num(v):
                    return -float(v)
                if isinstance(v, list):
                    return [(-x if is_num(x) else None) for x in v]
                return None
            return v
        if k == "cond":
            return self.ev(e[2], sc) if truth(self.ev(e[1], sc)) else self.ev(e[3], sc)
        if k == "index":
            v, i = self.ev(e[1], sc), self.ev(e[2], sc)
            if isinstance(v, (list, str)) and is_num(i) and 0 <= int(i) < len(v):
                return v[int(i)]
            return None
        if k == "member":
            v = self.ev(e[1], sc)
            idx = {"x": 0, "y": 1, "z": 2}.get(e[2])
            return v[idx] if isinstance(v, list) and idx is not None and idx < len(v) else None
        if k == "list":
            out = []
            for item in e[1]:
                self.emit(item, sc, out)
                if len(out) > MAX_LIST:
                    raise ScadError("list too long")
            return out
        if k == "range":
            a = self.ev(e[1], sc)
            s = self.ev(e[2], sc) if e[2] is not None else 1.0
            b = self.ev(e[3], sc)
            return self.expand_range(a, s, b)
        if k == "let":
            inner = Scope(sc)
            for name, v in e[1]:
                inner.vars[name] = self.ev(v, inner)
            return self.ev(e[2], inner)
        if k == "call":
            return self.call(e[1], e[2], sc)
        if k == "fnlit":
            return FnVal(e[1], e[2], sc)
        if k == "callv":
            f = self.ev(e[1], sc)
            if not isinstance(f, FnVal):
                raise ScadError("only functions can be called")
            return self.call_fn(f.params, f.body, f.scope, [(n, self.ev(a, sc)) for n, a in e[2]], "function")
        raise ScadError("unsupported expression")

    def expand_range(self, a, s, b):
        if not (is_num(a) and is_num(s) and is_num(b)):
            raise ScadError("a range needs numbers")
        a, s, b = float(a), float(s), float(b)
        if s == 0:
            raise ScadError("a range step cannot be 0")
        n = math.floor((b - a) / s + 1e-9) + 1 if (b - a) / s >= -1e-9 else 0
        if n > MAX_LIST:
            raise ScadError("range too long")
        return [a + i * s for i in range(max(0, n))]

    def emit(self, item, sc, out):
        self.tick()
        k = item[0]
        if k == "lcfor":
            for scope in self.bindings(item[1], sc):
                self.loop_tick()
                self.emit(item[2], scope, out)
                if len(out) > MAX_LIST:
                    raise ScadError("list too long")
        elif k == "lcif":
            if truth(self.ev(item[1], sc)):
                self.emit(item[2], sc, out)
            elif item[3] is not None:
                self.emit(item[3], sc, out)
        elif k == "lclet":
            inner = Scope(sc)
            for name, v in item[1]:
                inner.vars[name] = self.ev(v, inner)
            self.emit(item[2], inner, out)
        elif k == "each":
            v = self.ev(item[1], sc)
            if isinstance(v, list):
                out.extend(v)
            elif v is not None:
                out.append(v)
        else:
            out.append(self.ev(item, sc))

    def bindings(self, binds, sc):
        """Scopes for the cartesian product of `name = list` bindings (the last name varies fastest)."""
        def rec(i, scope):
            if i == len(binds):
                yield scope
                return
            name, e = binds[i]
            vals = self.ev(e, scope)
            if not isinstance(vals, list):
                vals = [] if vals is None else [vals]
            for v in vals:
                inner = Scope(scope)
                inner.vars[name] = v
                yield from rec(i + 1, inner)
        return rec(0, sc)

    def call(self, name, args, sc):
        d = sc.find_def("f", name)
        vals = [(n, self.ev(a, sc)) for n, a in args]
        if d is not None:
            return self.call_fn(*d, vals, name)
        v = sc.get(name)
        if isinstance(v, FnVal):  # a variable holding a function literal
            return self.call_fn(v.params, v.body, v.scope, vals, name)
        if name == "is_function":
            return len(vals) == 1 and isinstance(vals[0][1], FnVal)
        f = FUNCS.get(name)
        if f is None:
            raise ScadError(f"unknown function {name}")
        if any(n is not None for n, _ in vals):
            raise ScadError(f"{name}: named arguments are not supported")
        try:
            return f(*[v for _, v in vals])
        except TypeError:
            raise ScadError(f"{name}: wrong arguments") from None

    def call_fn(self, params, body, closure, vals, name):
        self.depth += 1
        try:
            if self.depth > MAX_DEPTH:
                raise ScadError("function nesting too deep")
            inner = Scope(closure)
            self.bind(inner, params, vals, name)
            return self.ev(body, inner)
        finally:
            self.depth -= 1

    def bind(self, scope, params, vals, what):
        names = [p for p, _ in params]
        pos = [v for n, v in vals if n is None]
        if len(pos) > len(names):
            raise ScadError(f"{what}: too many arguments")
        for n, v in zip(names, pos):
            scope.vars[n] = v
        for n, v in vals:
            if n is not None:
                if n.startswith("$"):
                    scope.vars[n] = v
                elif n in names:
                    scope.vars[n] = v
                else:
                    raise ScadError(f"{what}: no parameter {n}")
        for n, default in params:
            if n not in scope.vars:
                scope.vars[n] = self.ev(default, scope) if default is not None else None

    # ---- statements -> list of G
    def run_block(self, stmts, sc):
        # definitions and plain assignments first (a scope's modules, functions and values are visible throughout it)
        for s in stmts:
            if s[0] == "module":
                sc.defs[("m", s[1])] = (s[2], s[3], sc)
            elif s[0] == "function":
                sc.defs[("f", s[1])] = (s[2], s[3], sc)
        out = []
        for s in stmts:
            k = s[0]
            if k == "assign":
                self.tick()
                sc.vars[s[1]] = self.ev(s[2], sc)
            elif k in ("module", "function", "empty"):
                continue
            else:
                out.extend(self.exec(s, sc))
        return out

    def exec(self, s, sc):
        self.tick()
        k = s[0]
        if k == "empty":
            return []
        if k == "block":
            return self.run_block(s[1], Scope(sc))
        if k == "assign":
            sc.vars[s[1]] = self.ev(s[2], sc)
            return []
        if k in ("module", "function"):
            sc.defs[("m" if k == "module" else "f", s[1])] = (s[2], s[3], sc)
            return []
        if k == "include":
            self.depth += 1
            try:
                if self.depth > 8:
                    raise ScadError("includes nested too deep")
                return self.run_block(self.load(s[1]), sc)
            finally:
                self.depth -= 1
        if k == "use":
            self.depth += 1
            try:
                if self.depth > 8:
                    raise ScadError("includes nested too deep")
                inner = Scope(None)
                prog = self.load(s[1])
                for t in prog:  # only what the file defines; its own geometry is not wanted
                    if t[0] in ("module", "function"):
                        inner.defs[("m" if t[0] == "module" else "f", t[1])] = (t[2], t[3], inner)
                for t in prog:
                    if t[0] == "assign":
                        inner.vars[t[1]] = self.ev(t[2], inner)
                    elif t[0] == "include":
                        self.run_block([t], inner)
                for key, val in inner.defs.items():
                    sc.defs[key] = val
                return []
            finally:
                self.depth -= 1
        if k == "if":
            if truth(self.ev(s[1], sc)):
                return self.exec(s[2], sc)
            return self.exec(s[3], sc) if s[3] is not None else []
        if k == "letstmt":
            inner = Scope(sc)
            for name, v in s[1]:
                inner.vars[name] = self.ev(v, inner)
            return self.exec(s[2], inner)
        if k == "for":
            results = []
            for scope in self.bindings(s[1], sc):
                self.loop_tick()
                results.append(self.exec(s[2], scope))
            if s[3]:  # intersection_for
                return self.boolean("intersection", [r for r in results if r])
            return [g for r in results for g in r]
        if k == "inst":
            return self.inst(s, sc)
        if k == "root":
            out = self.exec(s[1], sc)
            self.roots.extend(out)
            return out
        raise ScadError("unsupported statement")

    def child_groups(self, child, sc):
        """The child statements of an instantiation, one group of shapes each."""
        stmts = child[1] if child[0] == "block" else [child]
        scope = Scope(sc) if child[0] == "block" else sc
        for t in stmts:
            if t[0] in ("module", "function"):
                scope.defs[("m" if t[0] == "module" else "f", t[1])] = (t[2], t[3], scope)
        groups = []
        for t in stmts:
            if t[0] == "assign":
                scope.vars[t[1]] = self.ev(t[2], scope)
            elif t[0] in ("empty", "module", "function"):
                continue
            else:
                groups.append(self.exec(t, scope))
        return groups

    def inst(self, s, sc):
        _, name, args, child = s
        d = sc.find_def("m", name)
        if d is not None:
            params, body, closure = d
            self.depth += 1
            try:
                if self.depth > MAX_DEPTH:
                    raise ScadError("module nesting too deep")
                inner = Scope(closure)
                vals = [(n, self.ev(a, sc)) for n, a in args]
                # A module called again with the same arguments, no children and the same special variables ($fn ...)
                # makes the same shapes (the language has no side effects on geometry): reuse them. Shapes are never
                # changed in place, so sharing them is safe; scripts that build one heavy body and then cut it several
                # ways (front half, back half ...) build it once.
                key = None
                if child[0] == "empty":
                    dollars, s_ = {}, sc
                    while s_ is not None:
                        for k_, v_ in s_.vars.items():
                            if k_.startswith("$") and k_ not in dollars:
                                dollars[k_] = v_
                        s_ = s_.parent
                    try:
                        key = (id(body), id(closure), repr(vals), repr(sorted(dollars.items())))
                    except RecursionError:
                        key = None
                    if key is not None and key in self.reuse:
                        self.reuse_hits += 1
                        out = self.reuse[key]
                        # reused shapes still count against the limits, as if built again (a module that calls
                        # itself twice would otherwise double its output at every level without any work)
                        self.solids += len(out)
                        if self.solids > MAX_SOLIDS:
                            raise ScadError("too many solids")
                        self.tick(len(out))
                        self.check_time()
                        return list(out)
                self.bind(inner, params, vals, name)
                inner.children = ([] if child[0] == "empty" else (child[1] if child[0] == "block" else [child]), sc)
                inner.vars["$children"] = float(len(inner.children[0]))
                out = self.exec(body, inner)
                if key is not None and len(self.reuse) < 2000:
                    self.reuse[key] = list(out)
                return out
            finally:
                self.depth -= 1
        if name == "children":
            held = sc.find_children()
            if held is None:
                return []
            stmts, caller = held
            vals = [self.ev(a, sc) for _, a in args]
            if vals and is_num(vals[0]):
                i = int(vals[0])
                stmts = [stmts[i]] if 0 <= i < len(stmts) else []
            out = []
            for t in stmts:
                out.extend(self.exec(t, caller))
            return out
        vals = [(n, self.ev(a, sc)) for n, a in args]
        return self.builtin(name, vals, child, sc)

    # ---- built-in modules
    def builtin(self, name, vals, child, sc):
        pos = [v for n, v in vals if n is None]
        kw = {n: v for n, v in vals if n is not None}

        def arg(names, defaults=None):
            if len(pos) > len(names):
                raise ScadError(f"{name}: too many arguments")
            a = dict(zip(names, pos))
            for k_, v in kw.items():
                if k_.startswith("$"):
                    continue
                if k_ not in names:
                    raise ScadError(f"{name}: unknown argument {k_}")
                a[k_] = v
            return a

        def num(v, what, positive=False):
            if not is_num(v) or isinstance(v, bool) or not math.isfinite(v) or abs(v) > 1e9:
                raise ScadError(f"{name}: {what} must be a finite number")
            if positive and v <= 0:
                raise ScadError(f"{name}: {what} must be positive")
            return float(v)

        def vec(v, n, what):
            if not isinstance(v, list) or len(v) not in n:
                raise ScadError(f"{name}: {what} must be a list of {'/'.join(map(str, n))} numbers")
            return [num(x, what) for x in v] + [0.0] * (3 - len(v))

        leaf = name in ("cube", "sphere", "cylinder", "circle", "square", "polygon", "polyhedron", "text")
        if leaf:
            if child[0] != "empty":
                raise ScadError(f"{name}: takes no children")
            return self.primitive(name, arg, num, vec)
        if name in ("echo", "assert"):
            return self.exec(child, sc) if child[0] != "empty" else []
        groups = self.child_groups(child, sc) if child[0] != "empty" else []
        flat = [g for grp in groups for g in grp]
        if name in ("color", "render", "group", "union"):
            if name == "union":
                return self.boolean("union", groups) if flat else []
            return flat
        if name in ("difference", "intersection"):
            return self.boolean(name, groups)
        if name == "translate":
            a = arg(["v"])
            v = vec(a.get("v", [0, 0, 0]), (2, 3), "v")
            return [self.move(g, lambda sh: sh.translate(*v), ("t", v)) for g in flat]
        if name == "rotate":
            a = arg(["a", "v"])
            return [self.rotate(g, a.get("a", 0), a.get("v"), num, vec) for g in flat]
        if name == "scale":
            a = arg(["v"])
            v = a.get("v", 1)
            v = [num(v, "v")] * 3 if is_num(v) and not isinstance(v, bool) else vec(v, (2, 3), "v")
            if len(a.get("v", [0, 0, 0])) == 2 if isinstance(a.get("v"), list) else False:
                v[2] = 1.0
            return [self.scale(g, v) for g in flat]
        if name == "mirror":
            a = arg(["v"])
            return [self.mirror(g, vec(a.get("v", [1, 0, 0]), (2, 3), "v")) for g in flat]
        if name == "multmatrix":
            a = arg(["m"])
            return [self.multmatrix(g, a.get("m"), num) for g in flat]
        if name == "hull":
            return self.hull(flat)
        if name == "offset":
            a = arg(["r", "delta", "chamfer"])
            return self.offset(flat, a, num)
        if name == "linear_extrude":
            a = arg(["height", "center", "convexity", "twist", "slices", "scale"])
            return self.linear_extrude(flat, a, num)
        if name == "rotate_extrude":
            a = arg(["angle", "convexity"])
            return self.rotate_extrude(flat, a, num)
        if name == "resize":
            a = arg(["newsize", "auto", "convexity"])
            return self.resize(flat, a, num, vec)
        if name == "minkowski":
            return self.minkowski(groups)
        if name == "projection":
            a = arg(["cut", "convexity"])
            return self.projection(flat, bool(a.get("cut", False)))
        if name in ("import", "surface"):
            raise ScadError(f"{name} reads other files, which an import cannot do (paste the shape in, or import the file itself)")
        raise ScadError(f"unknown module {name}")

    def primitive(self, name, arg, num, vec):
        self.count_solid()
        if name == "cube":
            a = arg(["size", "center"])
            size = a.get("size", 1)
            size = [num(size, "size", True)] * 3 if is_num(size) and not isinstance(size, bool) else vec(size, (3,), "size")
            if any(x <= 0 for x in size):
                raise ScadError("cube: size must be positive")
            c = a.get("center", False)
            part = _guard(lambda: sm.Box(*size), "cube")
            if not c:
                part = part.translate(size[0] / 2, size[1] / 2, size[2] / 2)
            return [G(3, part)]
        if name == "sphere":
            a = arg(["r", "d"])
            r = num(a["r"], "r", True) if "r" in a else (num(a["d"], "d", True) / 2 if "d" in a else 1.0)
            return [G(3, _guard(lambda: sm.Sphere(r), "sphere"), ("sph", r, 0.0, 0.0, 0.0))]
        if name == "cylinder":
            a = arg(["h", "r1", "r2", "center", "r", "d", "d1", "d2"])
            h = num(a.get("h", 1), "h", True)

            def radius(*keys, default):
                for k_, scale in keys:
                    if k_ in a:
                        return num(a[k_], k_, False) * scale
                return default
            r = radius(("r", 1), ("d", 0.5), default=1.0)
            r1 = radius(("r1", 1), ("d1", 0.5), default=r)
            r2 = radius(("r2", 1), ("d2", 0.5), default=r)
            if r1 < 0 or r2 < 0 or (r1 == 0 and r2 == 0):
                raise ScadError("cylinder: radius must be positive")
            z0 = -h / 2 if a.get("center", False) else 0.0
            if abs(r1 - r2) < 1e-12:
                part = _guard(lambda: sm.Cylinder(r1, h), "cylinder").translate(0, 0, z0 + h / 2)
                return [G(3, part, ("cyl", r1, 0.0, 0.0, z0, z0 + h))]
            part = _guard(lambda: sm.Cone(r1, r2, h), "cylinder").translate(0, 0, z0 + h / 2)
            return [G(3, part)]
        if name == "polyhedron":
            return [G(3, self.polyhedron(arg, num))]
        self.solids -= 1  # 2D shapes are not solids
        if name == "text":
            return self.text(arg, num)
        if name == "circle":
            a = arg(["r", "d"])
            r = num(a["r"], "r", True) if "r" in a else (num(a["d"], "d", True) / 2 if "d" in a else 1.0)
            return [G(2, _guard(lambda: sm.Circle(r), "circle"))]
        if name == "square":
            a = arg(["size", "center"])
            size = a.get("size", 1)
            w, h = ([num(size, "size", True)] * 2) if is_num(size) and not isinstance(size, bool) else vec(size, (2,), "size")[:2]
            if w <= 0 or h <= 0:
                raise ScadError("square: size must be positive")
            x0, y0 = (-w / 2, -h / 2) if a.get("center", False) else (0.0, 0.0)
            return [G(2, _guard(lambda: sm.Polygon((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)), "square"))]
        a = arg(["points", "paths", "convexity"])
        pts = a.get("points")
        if not isinstance(pts, list) or len(pts) < 3 or len(pts) > 5000 or any(not isinstance(q, list) or len(q) != 2 for q in pts):
            raise ScadError("polygon: needs 3 to 5000 points [x, y]")
        pts = [(num(x, "point"), num(y, "point")) for x, y in pts]
        paths = a.get("paths")
        loops = [[int(i) for i in p] for p in paths] if isinstance(paths, list) and paths and all(isinstance(p, list) for p in paths) else [list(range(len(pts)))]
        if any(i < 0 or i >= len(pts) for p in loops for i in p) or any(len(p) < 3 for p in loops):
            raise ScadError("polygon: bad paths")

        def build(p):
            return _guard(lambda: sm.Polygon(*[pts[i] for i in p]), "polygon")
        shape = build(loops[0])
        for hole in loops[1:]:
            shape = _guard(lambda: shape.cut(build(hole)), "polygon")
        return [G(2, shape)]

    def text(self, arg, num):
        a = arg(["text", "size", "font", "halign", "valign", "spacing", "direction", "language", "script"])
        t = a.get("text", "")
        t = t if isinstance(t, str) else _fmt(t)
        if len(t) > 500:
            raise ScadError("text: at most 500 characters")
        size = num(a.get("size", 10), "size", True)
        spacing = num(a.get("spacing", 1), "spacing", True)
        direction = a.get("direction", "ltr")
        if direction not in ("ltr", "rtl", "ttb", "btt"):
            raise ScadError("text: unknown direction")
        halign, valign = a.get("halign", "left"), a.get("valign", "baseline")
        if halign not in ("left", "center", "right") or valign not in ("baseline", "bottom", "top", "center"):
            raise ScadError("text: unknown halign / valign")
        if not t.strip():
            return []
        font = a.get("font")
        if not (isinstance(font, str) and "pixel" in font.lower()):
            # the kernel's own font (Lato), with exact outlines; capitals about as tall as the language's default font draws them
            line = t[::-1] if direction == "rtl" else t
            if direction in ("ttb", "btt"):
                line = "\n".join(t if direction == "ttb" else t[::-1])
            ax = {"left": sm.Align.MIN, "center": sm.Align.CENTER, "right": sm.Align.MAX}[halign]
            ay = {"baseline": sm.Align.MIN, "bottom": sm.Align.MIN, "top": sm.Align.MAX, "center": sm.Align.CENTER}[valign]
            cap = size * 0.955
            sk = None
            for f in [None, *cjk_fonts()]:  # Lato, then the system's Japanese font (server only)
                try:
                    sk = sm.Text(line, cap, align=(ax, ay), spacing=(spacing - 1) * 0.8 * size, **({"font": f} if f is not None else {}))
                    break
                except Exception as e:  # noqa: BLE001 - the browser build reports a missing glyph as a JavaScript error
                    if "no glyph for" not in str(e):
                        raise ScadError(f"text: {str(e).strip().splitlines()[-1][:200]}") from None
            # still none: a character no font here has; the pixel font draws the text
            if sk is not None:
                if valign == "bottom":
                    sk = sk.translate(0, -list(sk.bbox().min)[1], 0)
                return [G(2, sk)]
        return self.text_pixel(t, size, spacing, halign, valign)

    def text_pixel(self, t, size, spacing, halign, valign):
        a = {"halign": halign, "valign": valign}
        cell = size / 7.0
        width = (6 * spacing * (len(t) - 1) + 5) * cell if t else 0.0
        ox = {"left": 0.0, "center": -width / 2, "right": -width}.get(a.get("halign", "left"))
        oy = {"baseline": 0.0, "bottom": 0.0, "top": -size, "center": -size / 2}.get(a.get("valign", "baseline"))
        if ox is None or oy is None:
            raise ScadError("text: unknown halign / valign")
        out = []
        for i, ch in enumerate(t):
            x0 = ox + 6 * spacing * i * cell
            for outer, holes in _glyph_loops(ch):
                def poly(lp):
                    return _guard(lambda: sm.Polygon(*[(x0 + x * cell, oy + y * cell) for x, y in lp]), "text")
                shape = poly(outer)
                for h in holes:
                    shape = _guard(lambda: shape.cut(poly(h)), "text")
                out.append(G(2, shape))
        if len(out) > 400:
            raise ScadError("text: too many letters")
        return out

    def polyhedron(self, arg, num):
        a = arg(["points", "faces", "triangles", "convexity"])
        pts, faces = a.get("points"), a.get("faces", a.get("triangles"))
        if not isinstance(pts, list) or not 4 <= len(pts) <= 20000 or any(not isinstance(q, list) or len(q) != 3 for q in pts):
            raise ScadError("polyhedron: needs 4 to 20000 points [x, y, z]")
        if not isinstance(faces, list) or not faces or len(faces) > 40000 or any(not isinstance(f, list) or len(f) < 3 for f in faces):
            raise ScadError("polyhedron: needs faces (lists of point indices)")
        pts = [[num(c, "point") for c in q] for q in pts]
        tris = []
        for f in faces:
            idx = []
            for i in f:
                if not is_num(i) or isinstance(i, bool) or int(i) != i or not 0 <= int(i) < len(pts):
                    raise ScadError("polyhedron: bad point index in a face")
                idx.append(int(i))
            for k in range(1, len(idx) - 1):  # faces run clockwise seen from outside: reverse them for the kernel
                tris.append((idx[0], idx[k + 1], idx[k]))
        import numpy as np
        mesh = sm.Mesh(np.array(pts, dtype=float), np.array(tris, dtype=np.int64))
        return _guard(lambda: mesh.to_part(20000), "polyhedron")

    # ---- operations on shapes
    def move(self, g, fn, kind=None):
        sh = _guard(lambda: fn(g.shape), "transform")
        meta = g.meta
        if meta and kind and kind[0] == "t":
            v = kind[1]
            if meta[0] == "sph":
                meta = ("sph", meta[1], meta[2] + v[0], meta[3] + v[1], meta[4] + v[2])
            else:
                meta = ("cyl", meta[1], meta[2] + v[0], meta[3] + v[1], meta[4] + v[2], meta[5] + v[2])
        else:
            meta = None
        return G(g.dim, sh, meta)

    def rotate(self, g, a, v, num, vec):
        if is_num(a) and not isinstance(a, bool):
            ang = num(a, "a")
            if v is not None:
                axis = vec(v, (3,), "v")
                if not any(axis):
                    raise ScadError("rotate: the axis cannot be zero")
                return self.move(g, lambda sh: sh.rotate(sm.Axis((0, 0, 0), tuple(axis)), ang))
            steps = [(2, ang)]
        else:
            x, y, z = vec(a, (2, 3), "a")
            steps = [(0, x), (1, y), (2, z)]
        axes = [(1, 0, 0), (0, 1, 0), (0, 0, 1)]
        if g.dim == 2 and any(i != 2 and ang for i, ang in steps):
            raise ScadError("rotate: a 2D shape turns about Z only")
        out = g
        for i, ang in steps:
            if ang:
                out = self.move(out, lambda sh, i=i, ang=ang: sh.rotate(sm.Axis((0, 0, 0), axes[i]), ang))
        return out

    def scale(self, g, v):
        if any(abs(x) < 1e-12 for x in v):
            raise ScadError("scale: a factor cannot be 0")
        out = g
        for i, x in enumerate(v):
            if x < 0:
                n = [0, 0, 0]
                n[i] = 1
                out = self.mirror(out, n)
        f = tuple(abs(x) for x in v)
        if g.dim == 2:
            return self.move(out, lambda sh: sh.scale((f[0], f[1], 1.0)))
        return self.move(out, lambda sh: sh.scale(f))

    def mirror(self, g, n):
        if not any(n):
            raise ScadError("mirror: the normal cannot be zero")
        l = math.sqrt(sum(x * x for x in n))
        n = [x / l for x in n]
        ref = [1.0, 0.0, 0.0] if abs(n[0]) < 0.9 else [0.0, 1.0, 0.0]
        xdir = _cross(n, ref)
        lx = math.sqrt(sum(x * x for x in xdir))
        plane = sm.Plane((0, 0, 0), tuple(x / lx for x in xdir), tuple(n))
        return self.move(g, lambda sh: sh.mirror(plane))

    def multmatrix(self, g, m, num):
        if not (isinstance(m, list) and len(m) in (3, 4) and all(isinstance(r, list) and len(r) == 4 for r in m)):
            raise ScadError("multmatrix: needs a 4x4 matrix")
        R = [[num(m[r][c], "m") for c in range(3)] for r in range(3)]
        t = [num(m[r][3], "m") for r in range(3)]
        for i in range(3):
            for j in range(3):
                dot = sum(R[k][i] * R[k][j] for k in range(3))
                if abs(dot - (1.0 if i == j else 0.0)) > 1e-6:
                    raise ScadError("multmatrix: only rotations and moves are supported")
        det = (R[0][0] * (R[1][1] * R[2][2] - R[1][2] * R[2][1]) - R[0][1] * (R[1][0] * R[2][2] - R[1][2] * R[2][0])
               + R[0][2] * (R[1][0] * R[2][1] - R[1][1] * R[2][0]))
        if det < 0:
            raise ScadError("multmatrix: mirroring matrices are not supported (use mirror)")
        tr = R[0][0] + R[1][1] + R[2][2]
        angle = math.degrees(math.acos(max(-1.0, min(1.0, (tr - 1) / 2))))
        out = g
        if angle > 1e-9:
            if abs(angle - 180) < 1e-6:  # half a turn: the axis is the dominant direction of R + I
                col = max(range(3), key=lambda c: R[c][c])
                axis = [R[r][col] + (1.0 if r == col else 0.0) for r in range(3)]
            else:
                axis = [R[2][1] - R[1][2], R[0][2] - R[2][0], R[1][0] - R[0][1]]
            l = math.sqrt(sum(x * x for x in axis))
            axis = [x / l for x in axis]
            out = self.move(out, lambda sh: sh.rotate(sm.Axis((0, 0, 0), tuple(axis)), angle))
        if any(t):
            out = self.move(out, lambda sh: sh.translate(*t), ("t", t))
        return out

    def combine(self, kind, shapes):
        base = shapes[0]
        for other in shapes[1:]:
            base = _guard(lambda: getattr(base, kind)(other), kind)
        return base

    def boolean(self, name, groups):
        groups = [g for g in groups if g]
        if not groups:
            return []
        if name == "union":
            flat = [g for grp in groups for g in grp]
            dims = {g.dim for g in flat}
            if len(dims) > 1:
                raise ScadError("union: cannot mix 2D and 3D shapes")
            if len(flat) == 1:
                return flat
            if frozenset(map(id, flat)) in self.settled:  # these already failed to join each other: do not try again
                return flat
            acc, apart = flat[0].shape, []
            for g in flat[1:]:
                try:
                    acc = acc.fuse(g.shape)
                except (sm.ModelingError, ValueError, TypeError, ArithmeticError):
                    apart.append(g)  # touching only along an edge or a point: it stays a body of its own
            out = [G(flat[0].dim, acc)] + apart
            if apart:
                self.settled.add(frozenset(map(id, out)))
            return out
        # Each operand is the union of its group; a union that left pieces apart (they only touch) keeps all of them:
        # every piece of the base is cut (or intersected) on its own, so none is dropped.
        parts = [self.boolean("union", [grp]) for grp in groups]
        if len({g.dim for grp in parts for g in grp}) > 1:
            raise ScadError(f"{name}: cannot mix 2D and 3D shapes")
        if len(parts) == 1:
            return parts[0]
        current = parts[0]
        if name == "difference":
            tools = [t for grp in parts[1:] for t in grp]
            out = []
            for piece in current:
                shape = piece.shape
                for t in tools:
                    if _apart(shape, t.shape):  # a tool that does not reach the piece changes nothing: skip the kernel call
                        continue
                    shape = _guard(lambda: shape.cut(t.shape), "cut")
                if not _empty(shape):
                    out.append(G(piece.dim, shape))
            return out
        for grp in parts[1:]:  # intersection: what every operand shares; A & (B1 + B2) = (A & B1) + (A & B2)
            nxt = []
            for piece in current:
                for t in grp:
                    if _apart(piece.shape, t.shape):
                        continue
                    r = _guard(lambda: piece.shape.intersect(t.shape), "intersect")
                    if not _empty(r):
                        nxt.append(G(piece.dim, r))
            current = nxt
        return current

    def hull(self, flat):
        if not flat:
            return []
        if all(g.dim == 2 for g in flat):
            return [G(2, _guard(lambda: sm.Hull(*[g.shape for g in flat]), "hull"))]
        if all(g.dim == 3 and g.meta and g.meta[0] == "cyl" for g in flat):
            z0s = {round(g.meta[4], 9) for g in flat}
            z1s = {round(g.meta[5], 9) for g in flat}
            if len(z0s) == 1 and len(z1s) == 1:
                z0, z1 = flat[0].meta[4], flat[0].meta[5]
                circles = [sm.Circle(g.meta[1]).translate(g.meta[2], g.meta[3], 0) for g in flat]
                outline = _guard(lambda: sm.Hull(*circles), "hull")
                part = _guard(lambda: sm.extrude(outline, z1 - z0), "hull").translate(0, 0, z0)
                return [G(3, part)]
        if any(g.dim != 3 for g in flat):
            raise ScadError("hull: cannot mix 2D and 3D shapes")
        # any other 3D shapes: the convex hull of their tessellations (curved faces become facets)
        pts = []
        for g in flat:
            m = _guard(lambda: g.shape.mesh(), "hull")
            pts.extend(tuple(float(c) for c in v) for v in m.vertices.tolist())
        vertices, tris = hull3d(pts)
        import numpy as np
        mesh = sm.Mesh(np.array(vertices, dtype=float), np.array(tris, dtype=np.int64))
        self.count_solid()
        return [G(3, _guard(lambda: mesh.to_part(), "hull"))]

    def offset(self, flat, a, num):
        if not flat:
            return []
        if any(g.dim != 2 for g in flat):
            raise ScadError("offset: needs 2D shapes")
        sk = self.boolean("union", [flat])[0].shape
        if "r" in a:
            d, corners = num(a["r"], "r"), "round"
        elif "delta" in a:
            d, corners = num(a["delta"], "delta"), "chamfer" if a.get("chamfer") else "sharp"
        else:
            raise ScadError("offset: needs r or delta")
        if d == 0:
            return [G(2, sk)]
        return [G(2, _guard(lambda: sk.offset(d, corners=corners), "offset"))]

    def linear_extrude(self, flat, a, num):
        if not flat:
            return []
        if any(g.dim != 2 for g in flat):
            raise ScadError("linear_extrude: needs 2D shapes")
        h = num(a.get("height", 1), "height", True)
        twist = num(a.get("twist", 0) if a.get("twist") is not None else 0, "twist")
        sc_ = a.get("scale", 1)
        if sc_ is None:
            sc_ = 1
        if isinstance(sc_, list):
            if len(sc_) != 2:
                raise ScadError("linear_extrude: scale must be a number or [x, y]")
            sx, sy = num(sc_[0], "scale"), num(sc_[1], "scale")
            sc_ = sx if abs(sx - sy) <= 1e-12 else (sx, sy)
        sk = self.boolean("union", [flat])[0].shape
        self.count_solid()
        if isinstance(sc_, tuple):  # different in x and y: a ruled loft to the stretched outline
            if min(sc_) <= 1e-9:
                raise ScadError("linear_extrude: a scale that differs in x and y must be positive in both")
            top = _guard(lambda: sk.scale((sc_[0], sc_[1], 1.0)).translate(0, 0, h), "linear_extrude scale")
            part = _guard(lambda: sm.loft([sk, top], ruled=True), "linear_extrude scale")
            sc_ = 1.0
        else:
            sc_ = num(sc_, "scale")
            if sc_ < 0:
                raise ScadError("linear_extrude: scale cannot be negative")
            part = _guard(lambda: sm.extrude(sk, h), "linear_extrude")
        if abs(sc_ - 1) > 1e-12:
            if sc_ < 1e-6:  # to a point: a cone-like tip; a tiny top face stands in for it
                sc_ = 1e-6
            part = _guard(lambda: part.taper(sc_, start=0.0, end=h), "linear_extrude scale")
        if abs(twist) > 3600:
            raise ScadError("linear_extrude: twist is limited to 3600 degrees")
        if abs(twist) > 1e-12:  # the language turns the top clockwise seen from above
            part = _guard(lambda: part.twist(-twist, start=0.0, end=h), "linear_extrude twist")
        if a.get("center", False):
            part = part.translate(0, 0, -h / 2)
        return [G(3, part)]

    def resize(self, flat, a, num, vec):
        if not flat:
            return []
        dims = {g.dim for g in flat}
        if len(dims) > 1:
            raise ScadError("resize: cannot mix 2D and 3D shapes")
        new = a.get("newsize")
        new = [num(x, "newsize") for x in vec(new, (2, 3), "newsize")]
        auto = a.get("auto", False)
        auto = [bool(x) for x in auto] + [False] * (3 - len(auto)) if isinstance(auto, list) else [bool(auto)] * 3
        lo, hi = [math.inf] * 3, [-math.inf] * 3
        for g in flat:
            bb = _guard(lambda: g.shape.bbox(), "resize")
            for i, (l, h) in enumerate(zip(list(bb.min), list(bb.max))):
                lo[i], hi[i] = min(lo[i], l), max(hi[i], h)
        size = [h - l for l, h in zip(lo, hi)]
        n = 2 if dims == {2} else 3
        f = [new[i] / size[i] if new[i] > 0 and size[i] > 1e-12 else None for i in range(n)]
        given = [x for x in f if x is not None]
        if not given:
            return flat
        for i in range(n):
            if f[i] is None:
                f[i] = max(given) if auto[i] else 1.0
        if n == 2:
            f.append(1.0)
        return [self.scale(g, f) for g in flat]

    def minkowski(self, groups):
        flat = [g for grp in groups for g in grp]
        if not flat:
            return []
        if len({g.dim for g in flat}) > 1:
            raise ScadError("minkowski: cannot mix 2D and 3D shapes")
        shapes = [self.boolean("union", [grp])[0] for grp in groups if grp]
        acc = shapes[0]
        for other in shapes[1:]:
            acc = self.minkowski2(acc, other)
        return [acc]

    def minkowski2(self, a, b):
        # a ball (or a disc) rolled around a shape is an exact rounded offset, whatever the shape
        for x, y in ((a, b), (b, a)):
            if x.dim == 3 and x.meta and x.meta[0] == "sph":
                r, c = x.meta[1], x.meta[2:5]
                part = _guard(lambda: y.shape.offset(r, corners="round"), "minkowski")
                return G(3, part.translate(*c) if any(c) else part)
            if x.dim == 2 and _is_circle(x.shape):
                r, c = _is_circle(x.shape)
                sk = _guard(lambda: y.shape.offset(r, corners="round"), "minkowski")
                return G(2, sk.translate(c[0], c[1], 0) if any(c) else sk)
        # an upright cylinder around a straight-sided prism: the prism's footprint grown round, extruded
        for x, y in ((a, b), (b, a)):
            if x.dim == 3 and x.meta and x.meta[0] == "cyl" and y.dim == 3:
                foot = _prism(y.shape)
                if foot is not None:
                    sk, z0, z1 = foot
                    r, cx, cy, c0, c1 = x.meta[1:6]
                    grown = _guard(lambda: sk.offset(r, corners="round"), "minkowski")
                    part = _guard(lambda: sm.extrude(grown, (z1 - z0) + (c1 - c0)), "minkowski")
                    return G(3, part.translate(cx, cy, z0 + c0))
        # otherwise both must be convex: the hull of one shape placed at every corner of the other
        for x in (a, b):
            if not _is_convex(x):
                raise ScadError("minkowski: besides a sphere or a circle, only convex shapes can be combined")
        flat_a = _is_convex(a, exact=True)
        base, tool = (a, b) if flat_a or not _is_convex(b, exact=True) else (b, a)
        if not _is_convex(base, exact=True):
            base_pts = _mesh_points(base)
        else:
            base_pts = _corners(base)
        copies = [self.move(tool, lambda sh, v=v: sh.translate(*v), ("t", list(v))) for v in base_pts]
        if len(copies) > 400:
            raise ScadError("minkowski: too many corners")
        return self.hull(copies)[0]

    def projection(self, flat, cut):
        if not flat:
            return []
        if any(g.dim != 3 for g in flat):
            raise ScadError("projection: needs 3D shapes")
        out = []
        for g in flat:
            if cut:
                bb = _guard(lambda: g.shape.bbox(), "projection")
                if list(bb.min)[2] > 1e-9 or list(bb.max)[2] < -1e-9:
                    continue
                try:
                    sk = g.shape.section(sm.Plane((0, 0, 0), (1, 0, 0), (0, 0, 1)))
                except (sm.ModelingError, ValueError, TypeError, ArithmeticError):
                    continue  # the plane only touches it
                out.append(G(2, sk))
            else:
                out.extend(G(2, sk) for sk in _shadow(g.shape))
        if not out:
            raise ScadError("projection: nothing is left (cut=true: does the shape cross z = 0?)")
        return out

    def rotate_extrude(self, flat, a, num):
        if not flat:
            return []
        if any(g.dim != 2 for g in flat):
            raise ScadError("rotate_extrude: needs 2D shapes")
        angle = num(a.get("angle", 360), "angle")
        sk = self.boolean("union", [flat])[0].shape
        bb = sk.bbox()
        if list(bb.min)[0] < -1e-9:
            raise ScadError("rotate_extrude: the shape must lie at x >= 0")
        self.count_solid()
        # the profile's x becomes the radius and its y the height: revolve about Y, then stand Y up as Z
        part = _guard(lambda: sm.revolve(sk, sm.Axis((0, 0, 0), (0, 1, 0)), angle), "rotate_extrude")
        return [G(3, part.rotate(sm.Axis((0, 0, 0), (1, 0, 0)), 90))]


# ---------------------------------------------------------------- entry points

def read_files(source):
    """-> (files {name: source}, main name) from one script or a bundle."""
    if source.startswith(BUNDLE_MAGIC):
        if len(source) > MAX_BUNDLE:
            raise ScadError("bundle too large")
        try:
            data = json.loads(source[len(BUNDLE_MAGIC):])
            files, main = data["files"], data["main"]
        except (ValueError, KeyError, TypeError):
            raise ScadError("bad bundle") from None
        if not isinstance(files, dict) or not files or len(files) > MAX_FILES or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            raise ScadError("bad bundle")
        files = {k.replace("\\", "/").rsplit("/", 1)[-1]: v for k, v in files.items()}
        main = str(main).replace("\\", "/").rsplit("/", 1)[-1]
        if main not in files:
            raise ScadError("bundle: the main file is missing")
        return files, main
    return {"main.scad": source}, "main.scad"


class _quiet_failures:
    """While a script is evaluated, a Boolean that fails (two shapes that only touch: they stay apart) skips smlibpy's
    explanation of the failure. That explanation is only text for an error message nobody reads here, and it can cost
    seconds per failure (it classifies sample points of both operands). The Boolean itself, its retries and its result
    are unchanged."""

    def __enter__(self):
        self.orig = getattr(sm.Part, "_boolean_hint", None)
        if callable(self.orig):
            sm.Part._boolean_hint = lambda *a, **k: "(not explained while importing a script)"

    def __exit__(self, *exc):
        if callable(self.orig):
            sm.Part._boolean_hint = self.orig
        return False


def evaluate(source, commands=None, prefix="S"):
    """The shapes a script (or a bundle of scripts) makes: a list of Parts / Shells, one per top-level solid."""
    with _quiet_failures():
        return _evaluate(source)


def _evaluate(source):
    try:
        files, main = read_files(source)
        it = Interp(files, main)
        shapes = it.run_block(it.load(main), Scope(None))
        if it.roots:
            shapes = it.roots
    except RecursionError:
        raise ScadError("nesting limit exceeded") from None
    if not shapes:
        raise ScadError("SCAD contains no solids")
    if any(g.dim != 3 for g in shapes):
        raise ScadError("2D shapes need linear_extrude (or rotate_extrude) to become solids")
    if len(shapes) > MAX_SOLIDS:
        raise ScadError("too many solids")
    return [g.shape for g in shapes]
