"""Compile a task function into starting AIGs by running it on symbolic integers.

    python3 -m harness.function_aig --case data/baseline/ex274 --truth TRUTH \
        --config configs/baseline/function.json --out DIR

The Python function is executed once per style. Its integers become words of AIG
literals with a known value range, and every operator is replaced by a fixed circuit
template. Nodes that compute the same function of the inputs are merged while building.
No LLM, random choice or search is involved, so the same function, style and
code always give the same file. Every graph is checked against the full truth table and
the run fails if one differs. starts.json lists the graphs and marks the Pareto front.

Supported: + - * // % << >> & | ^ ~, comparisons, and/or/not, abs, isqrt, constant table
lookup, conditional expressions, and if statements that only assign local variables.
Loop bounds must not depend on the input. Anything else raises Unsupported.
"""

import argparse
import ast
import hashlib
import importlib.util
import itertools
import json
import math
import operator
from pathlib import Path
import sys

from bench.verify import MAX_INPUTS, verify


def _load():
    """Private copies of the image modules, with the verifier's input bound."""
    loaded = {}
    previous = sys.modules.get("aigtools")
    try:
        for name in ("aigtools", "aigwords"):
            path = Path(__file__).with_name("images") / f"{name}.py"
            spec = importlib.util.spec_from_file_location(name, path)
            loaded[name] = module = importlib.util.module_from_spec(spec)
            if name == "aigtools":
                sys.modules[name] = module
            spec.loader.exec_module(module)
            if hasattr(module, "MAX_INPUTS"):
                module.MAX_INPUTS = MAX_INPUTS
    finally:
        if previous is None:
            sys.modules.pop("aigtools", None)
        else:
            sys.modules["aigtools"] = previous
    return loaded["aigwords"]


aigwords = _load()

STYLES = {
    "adder": aigwords.ADDERS,
    "multiplier": ("radix4", "greedy", "dadda"),
    "comparator": aigwords.COMPARATORS,
}


class Unsupported(ValueError):
    pass


class Builder(aigwords.Builder):
    """Knows the truth table of every literal over all inputs, so a gate that repeats a
    constant or an existing literal is never built. That trims words to the values they can
    really take and drops conditions that always hold. Multiplexers are remembered too.
    While merge is set, a gate on two of them with one select moves inside. That joins
    shifts into rotations, but inside adders it would build both cases of every carry."""

    merge = False

    def __init__(self, *widths):
        super().__init__(*widths)
        size = 1 << self.inputs
        self._all = (1 << size) - 1
        self._tables = [0]
        for i in range(self.inputs):  # input i is 0 for 2^i rows, then 1 for 2^i rows
            self._tables.append(self._all // ((1 << (2 << i)) - 1) * ((1 << (1 << i)) - 1) << (1 << i))
        self._known = {table: 2 * var for var, table in enumerate(self._tables)}
        self._mux = {}

    def table(self, lit):
        return self._tables[lit >> 1] ^ (self._all if lit & 1 else 0)

    def find(self, table):
        """The literal with this truth table, or None."""
        flip = table & 1  # row 0 of a stored table is 0
        lit = self._known.get(table ^ self._all if flip else table)
        return None if lit is None else lit ^ flip

    def _split(self, lit):
        """(select, then, other) when lit was built as a multiplexer, else None."""
        inner = self._mux.get(lit >> 1)
        return inner and (inner[0], inner[2] ^ lit & 1, inner[1] ^ lit & 1)

    def and_(self, a, b):
        table = self.table(a) & self.table(b)
        lit = self.find(table)
        if lit is None and self.merge:
            x, y = self._split(a), self._split(b)
            if x and y and x[0] == y[0]:  # one multiplexer instead of two
                return self.mux(x[0], self.and_(x[1], y[1]), self.and_(x[2], y[2]))
        return self.gate(a, b) if lit is None else lit

    def gate(self, a, b):
        """An AND that stays as it is."""
        table = self.table(a) & self.table(b)
        lit = self.find(table)
        if lit is None:
            lit = super().and_(a, b)
            self._tables.append(table)
            flip = table & 1
            self._known[table ^ self._all if flip else table] = lit ^ flip
        return lit

    def xor(self, a, b):
        p, q = self.table(a), self.table(b)
        # Leave one-gate results (an operand implies the other or its inverse) to and_.
        if self.find(p ^ q) is None and p & q and p & ~q and q & ~p and p | q != self._all:
            for x, y in ((a, b), (b, a)):  # x ^ (g & (x ^ z)) selects z or x
                for g, h in itertools.permutations(self._gates.get(y >> 1, ()), 2):
                    z = self.find(self.table(h) ^ self.table(x))
                    if z is not None:
                        return self.mux(g, z, x) ^ y & 1
        return super().xor(a, b)

    def add(self, a, b, carry_in=0, arch="ripple"):
        if arch == "ripple":
            return super().add(a, b, carry_in, arch)
        n = len(a)
        half = [self.xor(x, y) for x, y in zip(a, b)]
        gen = [self.and_(x, y) for x, y in zip(a, b)]
        prop = [self.or_(x, y) for x, y in zip(a, b)]  # part of half, one level earlier
        gen[0] = self.or_(gen[0], self.and_(prop[0], carry_in))

        def join(high, low):
            gen[high] = self.or_(gen[high], self.and_(prop[high], gen[low]))
            prop[high] = self.and_(prop[high], prop[low])

        steps = [1 << k for k in range(n.bit_length()) if 1 << k < n]
        if arch == "kogge_stone":
            for d in steps:
                for i in range(n - 1, d - 1, -1):
                    join(i, i - d)
        elif arch == "sklansky":
            for d in steps:
                for i in range(n):
                    if i & d:
                        join(i, (i // d) * d - 1)
        else:  # brent_kung
            for d in steps:
                for i in range(2 * d - 1, n, 2 * d):
                    join(i, i - d)
            for d in reversed(steps):
                for i in range(3 * d - 1, n, 2 * d):
                    join(i, i - d)
        return [self.xor(h, c) for h, c in zip(half, [carry_in, *gen])], gen[-1]

    def less(self, a, b, signed=False, arch="ripple", borrow=0):
        """1 when a < b + borrow. Only the ripple comparator takes a borrow."""
        if arch != "ripple":
            return super().less(a, b, signed, arch)
        if signed:
            a, b = [*a[:-1], a[-1] ^ 1], [*b[:-1], b[-1] ^ 1]
        for x, y in zip(a, b):
            borrow = self.or_(self.and_(x ^ 1, y), self.and_(self.or_(x ^ 1, y), borrow))
        return borrow

    def mux(self, select, then, other):
        if select & 1:
            select, then, other = select ^ 1, other, then
        for side in (0, 1):  # a branch that tests the same select again is already decided
            value = (other, then)[side]
            inner = self._mux.get(value >> 1)
            if inner and inner[0] == select:
                value = inner[1 + side] ^ value & 1
                then, other = (then, value) if side == 0 else (value, other)
        if select == 0:
            return other
        new = len(self._tables)
        lit = self.gate(self.gate(select, then) ^ 1, self.gate(select ^ 1, other) ^ 1) ^ 1
        if lit >> 1 >= new:
            flip = lit & 1
            self._mux.setdefault(lit >> 1, (select, other ^ flip, then ^ flip))
        return lit


class Int:
    """An integer in [low, high] held as bits, two's complement when low < 0."""

    __hash__ = None

    def __init__(self, circuit, bits, low, high):
        width = _width(low, high)
        self.c, self.low, self.high = circuit, low, high
        self.bits = circuit.b.extend(bits or [0], width, low < 0)
        self.origin = None  # (base, function) when self = function(base), see _derive

    def __bool__(self):
        raise Unsupported("the input decides a loop, a slice or another native Python branch")

    def __index__(self):
        raise Unsupported("a value that depends on the input is used as a native index or range")

    def word(self, width):
        return self.c.b.extend(self.bits, width, self.low < 0)


def _width(low, high):
    if low < 0:
        return max((-low - 1).bit_length(), high.bit_length() if high > 0 else 0) + 1
    return max(1, high.bit_length())


class Circuit:
    def __init__(self, inputs, style):
        self.b = Builder(inputs)
        self.style = style

    def lift(self, value):
        if isinstance(value, Int):
            return value
        if not isinstance(value, int):
            raise Unsupported(f"{type(value).__name__} value in an integer expression")
        value = int(value)
        return Int(self, self.b.constant(value, _width(value, value)), value, value)

    def make(self, bits, low, high):
        """A plain int when only one value is possible."""
        return low if low == high else Int(self, bits, low, high)

    def bit(self, literal):
        return literal if literal < 2 else Int(self, [literal], 0, 1)

    # Arithmetic

    def add(self, x, y):
        low, high = x.low + y.low, x.high + y.high
        width = _width(low, high)
        b, left, right = self.b, x.word(width), y.word(width)
        if all(b.table(p) & b.table(q) == 0 for p, q in zip(left, right)):  # never both 1: no carries
            return self.make(self.bitwise(b.or_, left, right), low, high)
        return self.make(b.add(left, right, arch=self.style["adder"])[0], low, high)

    def sub(self, x, y):
        low, high = x.low - y.high, x.high - y.low
        width = _width(low, high)
        return self.make(self.b.sub(x.word(width), y.word(width), self.style["adder"])[0], low, high)

    def abs(self, x):
        if x.low >= 0:
            return x
        width = len(x.bits)
        return self.make(self.b.abs_(x.bits, self.style["adder"])[:width], 0, max(-x.low, x.high))

    def _columns(self, columns, constant=0):
        """Sum bits by weight plus a constant, modulo 2^len(columns)."""
        b, adder = self.b, self.style["adder"]
        columns = [[t for t in column if t] + [1] * (constant >> i & 1) for i, column in enumerate(columns)]
        if self.style["multiplier"] == "dadda":
            return b._reduce(columns, "dadda", adder)
        keep, rows = 1 if adder == "ripple" else 2, ([], [])
        for i, column in enumerate(columns):  # add the three earliest bits first
            while len(column) > keep:
                column.sort(key=b.level, reverse=True)
                x, y, z = column.pop(), column.pop(), column.pop() if column else 0
                half = b.xor(x, y)
                column.append(b.xor(half, z))
                carry = b.or_(b.and_(x, y), b.and_(half, z))
                if carry and i + 1 < len(columns):
                    columns[i + 1].append(carry)
            for row in rows:
                row.append(column.pop() if column else 0)
        return rows[0] if keep == 1 else b.add(*rows, arch=adder)[0]

    def mul(self, x, y):
        b = self.b
        if x.bits == y.bits and (x.low < 0) == (y.low < 0):
            x = self.lift(self.abs(x))
            n = len(x.bits)
            columns = [[] for _ in range(2 * n)]
            for i in range(n):  # x_i x_j and x_j x_i are one term of twice the weight
                columns[2 * i].append(x.bits[i])
                for j in range(i + 1, n):
                    columns[i + j + 1].append(b.and_(x.bits[i], x.bits[j]))
            return self.make(self._columns(columns), x.low ** 2, x.high ** 2)
        corners = [i * j for i in (x.low, x.high) for j in (y.low, y.high)]
        low, high = min(corners), max(corners)
        if self.style["multiplier"] == "radix4":
            return self.make(self._radix4(x, y), low, high)
        signed = x.low < 0 or y.low < 0
        left = x.word(len(x.bits) + (signed and x.low >= 0))
        right = y.word(len(y.bits) + (signed and y.low >= 0))
        n, m = len(left), len(right)
        columns = [[] for _ in range(n + m)]
        for j in range(m):
            for i in range(n):  # Baugh-Wooley: invert the terms with exactly one sign bit
                columns[i + j].append(b.and_(left[i], right[j]) ^ (signed and (i == n - 1) != (j == m - 1)))
        constant = (1 << n - 1) + (1 << m - 1) + (1 << n + m - 1) if signed else 0
        return self.make(self._columns(columns, constant), low, high)

    def _radix4(self, x, y):
        """x * y with one row for two bits of y. A row selects 0, x, 2x or 3x, and all rows
        share one 3x. That takes fewer adders than two rows of ANDs once y has a few digits."""
        b = self.b
        if len(x.bits) < len(y.bits):
            x, y = y, x
        size, width = len(x.bits) + 2, len(x.bits) + len(y.bits)
        once, twice = x.word(size), [0, *x.word(size - 1)]
        three = b.add(once, twice, arch=self.style["adder"])[0]
        columns, constant, digits = [[] for _ in range(width + size)], 0, y.word(len(y.bits) + 1)
        for j in range(0, len(y.bits), 2):
            low, high = digits[j:j + 2]
            words = once, twice, three
            negative = y.low < 0 and j + 2 >= len(y.bits)
            if negative:  # the top digit is low - 2 high: 1, -2 or -1, where -v = ~v + 1
                words = once, b.invert(twice), b.invert(once)
                columns[j].append(high)
            selects = b.and_(low, high ^ 1), b.and_(high, low ^ 1), b.and_(low, high)
            for i, bits in enumerate(zip(*words)):
                shared = {}  # multiples with the same bit here need one gate
                for bit, select in zip(bits, selects):
                    shared.setdefault(bit, []).append(select)
                columns[i + j].append(b.any_([b.and_(b.any_(group), bit) for bit, group in shared.items()]))
            if negative or x.low < 0:  # the top bit s of the row counts as -s = (1 - s) - 1
                columns[j + size - 1][-1] ^= 1
                constant -= 1 << j + size - 1
        return self._columns(columns[:width], constant)

    def _take(self, rest, step, last):
        """(1 when step fits in rest, rest without it if so). The last call skips the rest."""
        b, adder = self.b, self.style["adder"]
        if adder != "ripple":
            less, borrow = b.sub(rest, step, adder)
            return borrow ^ 1, b.mux_word(borrow, rest, less)
        if last:
            return b.less(rest, step) ^ 1, rest
        borrow, flips = 0, []
        for r, s in zip(rest, step):  # nine gates a bit, one less than subtract and select
            flips.append(b.xor(s, borrow))
            borrow = b.or_(b.and_(s, borrow), b.and_(r ^ 1, flips[-1]))
        return borrow ^ 1, [b.xor(r, b.and_(flip, borrow ^ 1)) for r, flip in zip(rest, flips)]

    def divmod(self, x, y, remainder=True):
        if y.low == y.high and y.low > 0 and not y.low & y.low - 1:  # floor semantics, any sign
            shift = y.low.bit_length() - 1
            rest = x.high if 0 <= x.low and x.high < y.low else y.low - 1
            return self.shift(x, self.lift(shift), True), self.make(x.word(shift), 0, rest)
        if x.low < 0 or y.low < 0:
            raise Unsupported("// and % need operands that cannot be negative, unless the divisor is a power of two")
        quotient, width = [], len(y.bits) + 1
        divisor, rest = y.word(width), [0] * width
        for i in reversed(range(len(x.bits))):
            fits, rest = self._take([x.bits[i], *rest[:-1]], divisor, i == 0 and not remainder)
            quotient.append(fits)
        # Division by zero has no Python value. Its bits only survive if the function lets them.
        return (self.make(quotient[::-1], 0, x.high // max(1, y.low)),
                self.make(rest, 0, min(x.high, max(0, y.high - 1))))

    def isqrt(self, x):
        if x.low < 0:
            raise Unsupported("isqrt needs an operand that cannot be negative")
        b, adder, n = self.b, self.style["adder"], (len(x.bits) + 1) // 2
        width, bits = n + 2, [*x.bits, 0]
        rest, root = [0] * width, []  # root is least significant bit first
        for i in reversed(range(n)):
            shifted = [bits[2 * i], bits[2 * i + 1], *rest[:-2]]
            # Subtract 4 root + 1, or add 4 root + 3 after a negative remainder.
            keep = rest[-1] ^ 1
            step = [b.xor(s, keep) for s in b.extend([1, keep ^ 1, *root], width)]
            if i == 0 and adder == "ripple":  # only the sign, which is the missing carry
                fits = b.less(b.invert(shifted), step, borrow=keep)
            else:
                rest = b.add(shifted, step, keep, adder)[0]
                fits = rest[-1] ^ 1
            root = [fits, *root]
        return self.make(root, math.isqrt(x.low), math.isqrt(x.high))

    # Logic, comparison and selection

    def bitwise(self, gate, left, right):
        self.b.merge = True
        try:
            return [gate(p, q) for p, q in zip(left, right)]
        finally:
            self.b.merge = False

    def logic(self, x, y, gate, name):
        if x.low >= 0 and y.low >= 0:
            low, high = 0, min(x.high, y.high) if name == "and" else (1 << _width(0, max(x.high, y.high))) - 1
        elif name == "and" and (x.low >= 0 or y.low >= 0):
            low, high = 0, x.high if x.low >= 0 else y.high
        else:
            size = max(_width(x.low, x.high), _width(y.low, y.high)) + 1
            low, high = -(1 << size - 1), (1 << size - 1) - 1
        width = max(len(x.bits), len(y.bits)) + 1
        return self.make(self.bitwise(gate, x.word(width), y.word(width)), low, high)

    def less(self, x, y):
        if x.high < y.low:
            return 1
        if x.low >= y.high:
            return 0
        signed = x.low < 0 or y.low < 0
        width = max(len(x.bits), len(y.bits)) + signed
        return self.bit(self.b.less(x.word(width), y.word(width), signed, self.style["comparator"]))

    def equal(self, x, y):
        if x.high < y.low or y.high < x.low:
            return 0
        width = max(len(x.bits), len(y.bits)) + 1
        return self.bit(self.b.equal(x.word(width), y.word(width)))

    def shift(self, x, amount, right):
        if amount.low < 0:
            raise Unsupported("a shift amount can be negative")
        if amount.low == amount.high:
            k = amount.low
            if right:
                return self.make(x.bits[k:] or [x.bits[-1] if x.low < 0 else 0], x.low >> k, x.high >> k)
            return self.make([0] * k + x.bits, x.low << k, x.high << k)
        k = amount.high
        if amount.origin and 0 <= amount.origin[0].low and amount.origin[0].high < aigwords.MAX_OUTPUTS:
            # Select on the word that the amount was computed from. Then x << n and x >> (16 - n)
            # select on the same bits and merge into one rotation. This builds a row for every
            # value of that word, so to bound the time a word with more
            # values than there can be outputs is left out.
            base, function = amount.origin
            rows = [self.shift(x, self.lift(min(max(function(i), amount.low), k)), right)
                    for i in range(base.high + 1)]
            return self.lookup(rows, base)
        if right:
            low, high = min(x.low >> amount.low, x.low >> k), max(x.high >> amount.low, x.high >> k)
            return self.make(self.b.shift(x.bits, amount.bits, True, "sign" if x.low < 0 else "zero"), low, high)
        low, high = min(x.low << k, x.low), max(x.high << k, x.high)
        return self.make(self.b.shift(x.word(_width(low, high)), amount.bits), low, high)

    def choose(self, condition, then, other):
        if isinstance(then, (tuple, list)) and type(then) is type(other) and len(then) == len(other):
            return type(then)(self.choose(condition, t, o) for t, o in zip(then, other))
        if then is other:
            return then
        x, y = self.lift(then), self.lift(other)
        low, high = min(x.low, y.low), max(x.high, y.high)
        width = _width(low, high)
        return self.make(self.b.mux_word(self.truth(condition), x.word(width), y.word(width)), low, high)

    def truth(self, value):
        return self.b.any_(self.lift(value).bits) if isinstance(value, Int) else int(bool(value))

    def lookup(self, table, index):
        if not isinstance(index, Int):
            return table[index]
        if index.low < 0 or index.high >= len(table):
            raise Unsupported(f"table index range {index.low}..{index.high} is outside 0..{len(table) - 1}")
        rows = [self.lift(v) for v in table[:index.high + 1]]
        low, high = min(r.low for r in rows), max(r.high for r in rows)
        width = _width(low, high)
        return self.make(self.b.choose(index.bits, [r.word(width) for r in rows]), low, high)


def _derive(result, x, function):
    """Remember that result = function(x) on plain numbers, unless x has more bits than result."""
    base, inner = x.origin or (x, lambda value: value)
    if isinstance(result, Int) and result is not x and len(base.bits) <= len(result.bits):
        def composed(value):
            try:
                return function(inner(value))
            except (ValueError, ZeroDivisionError):  # Python never gets here either
                return 0
        result.origin = base, composed
    return result


def _operators():
    def binary(function, python=None):
        def forward(self, other):
            if not isinstance(other, (int, Int)):
                return NotImplemented
            result = function(self.c, self, self.c.lift(other))
            if python and not isinstance(other, Int):
                _derive(result, self, lambda value: python(value, other))
            return result

        def reverse(self, other):
            if not isinstance(other, (int, Int)):
                return NotImplemented
            result = function(self.c, self.c.lift(other), self)
            if python:
                _derive(result, self, lambda value: python(other, value))
            return result
        return forward, reverse

    for name, function in {
        "add": Circuit.add, "sub": Circuit.sub, "mul": Circuit.mul, "divmod": Circuit.divmod,
        "floordiv": lambda c, x, y: c.divmod(x, y, False)[0], "mod": lambda c, x, y: c.divmod(x, y)[1],
        "lshift": lambda c, x, y: c.shift(x, y, False), "rshift": lambda c, x, y: c.shift(x, y, True),
        "and": lambda c, x, y: c.logic(x, y, c.b.and_, "and"),
        "or": lambda c, x, y: c.logic(x, y, c.b.or_, "or"),
        "xor": lambda c, x, y: c.logic(x, y, c.b.xor, "xor"),
    }.items():
        forward, reverse = binary(function, getattr(operator, f"__{name}__", None))
        setattr(Int, f"__{name}__", forward)
        setattr(Int, f"__r{name}__", reverse)
    for name, function in {
        "lt": Circuit.less, "gt": lambda c, x, y: c.less(y, x),
        "le": lambda c, x, y: 1 - c.less(y, x), "ge": lambda c, x, y: 1 - c.less(x, y),
        "eq": Circuit.equal, "ne": lambda c, x, y: 1 - c.equal(x, y),
    }.items():
        setattr(Int, f"__{name}__", binary(function)[0])
    Int.__neg__ = lambda self: 0 - self
    Int.__pos__ = lambda self: self
    Int.__invert__ = lambda self: _derive(
        self.c.make([x ^ 1 for x in self.bits] + [1], -self.high - 1, -self.low - 1), self, operator.invert)
    Int.__abs__ = lambda self: self.c.abs(self)


_operators()


class Rewrite(ast.NodeTransformer):
    """Replace the control flow Python cannot overload by calls that build multiplexers."""

    def __init__(self):
        self.count = 0

    def call(self, name, *args):
        return ast.Call(ast.Name(name, ast.Load()), list(args), [])

    def thunk(self, node):
        return ast.Lambda(ast.arguments([], [], None, [], [], None, []), node)

    def visit_IfExp(self, node):
        self.generic_visit(node)
        return self.call("_if", node.test, self.thunk(node.body), self.thunk(node.orelse))

    def visit_BoolOp(self, node):
        self.generic_visit(node)
        name = "_and" if isinstance(node.op, ast.And) else "_or"
        return self.call(name, *map(self.thunk, node.values))

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        return self.call("_not", node.operand) if isinstance(node.op, ast.Not) else node

    def visit_Compare(self, node):
        self.generic_visit(node)
        if len(node.ops) > 1:
            raise Unsupported("chained comparison: split it with 'and'")
        return node

    def visit_Subscript(self, node):
        self.generic_visit(node)
        if isinstance(node.ctx, ast.Load) and not isinstance(node.slice, ast.Slice):
            return self.call("_get", node.value, node.slice)
        return node

    def visit_If(self, node):
        written = sorted({n.id for part in node.body + node.orelse for n in ast.walk(part)
                          if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)})
        plain = all(isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.If, ast.For, ast.Pass))
                    for part in node.body + node.orelse for n in ast.walk(part) if isinstance(n, ast.stmt))
        plain = plain and not any(isinstance(n, (ast.Subscript, ast.Attribute)) and isinstance(n.ctx, ast.Store)
                                  for part in node.body + node.orelse for n in ast.walk(part))
        self.generic_visit(node)
        self.count += 1
        test, old, then = (f"_{word}{self.count}" for word in ("test", "old", "then"))
        # Unbound names are read through locals() so that a branch may introduce a variable.
        lines = [f"{old} = _read(locals(), {written!r})", "BODY", f"{then} = _read(locals(), {written!r})"]
        lines += [f"{name} = {old}[{name!r}]" for name in written]
        lines += ["ORELSE"]
        lines += [f"{name} = _merge({test}, {then}[{name!r}], {name})" for name in written]
        merged = []
        for line in lines if plain else [f"_refuse({node.lineno})"]:
            merged += {"BODY": node.body, "ORELSE": node.orelse}.get(line) or (
                [] if line in ("BODY", "ORELSE") else ast.parse(line).body)
        symbolic = ast.If(self.call("_symbolic", ast.Name(test, ast.Load())), merged,
                          [ast.If(ast.Name(test, ast.Load()), node.body, node.orelse)])
        return [ast.Assign([ast.Name(test, ast.Store())], node.test), symbolic]


class _Unbound:
    pass


def _helpers(circuit):
    unbound = _Unbound()

    def merge(condition, then, other):
        if then is unbound or other is unbound:
            return unbound
        return circuit.choose(condition, then, other)

    def choose(condition, then, other):
        if isinstance(condition, Int):
            return circuit.choose(condition, then(), other())
        return then() if condition else other()

    def fold(stop):
        def run(first, *rest):  # like Python, the result is one of the operands
            value = first()
            if not rest:
                return value
            if not isinstance(value, Int):
                return value if bool(value) == stop else run(*rest)
            other = run(*rest)
            if isinstance(other, Int) and value.low >= 0 and other.low >= 0 and max(value.high, other.high) == 1:
                return value | other if stop else value & other
            return choose(value, lambda: value, lambda: other) if stop else choose(
                value, lambda: other, lambda: value)
        return run

    def refuse(line):
        raise Unsupported(f"line {line}: an if that depends on the input may only assign local variables")

    return dict(
        _if=choose, _and=fold(False), _or=fold(True),
        _not=lambda v: circuit.bit(circuit.truth(v) ^ 1) if isinstance(v, Int) else not v,
        _get=circuit.lookup, _merge=merge, _refuse=refuse, _symbolic=lambda v: isinstance(v, Int),
        _read=lambda scope, names: {name: scope.get(name, unbound) for name in names},
        isqrt=lambda v: circuit.isqrt(v) if isinstance(v, Int) else math.isqrt(v))


def build(source, case, style):
    """Return the aigtools.Aig of function f in source."""
    if set(style) != set(STYLES) or any(style[k] not in STYLES[k] for k in style):
        raise ValueError(f"style needs one of the known choices for each of {', '.join(STYLES)}: {style}")
    if case["inputs"] > MAX_INPUTS:  # every node keeps a table of 2^inputs bits
        raise ValueError(f"{case['inputs']} inputs, the limit is {MAX_INPUTS}")
    tree = ast.parse(source)
    tree.body = [n for n in tree.body
                 if not (isinstance(n, ast.ImportFrom) and n.module == "math" and
                         [(a.name, a.asname) for a in n.names] == [("isqrt", None)])]
    for node in ast.walk(tree):  # generated names start with an underscore
        name = getattr(node, "id", None) or getattr(node, "arg", None) or getattr(node, "name", None)
        if isinstance(name, str) and name.startswith("_") and name != "_":
            raise Unsupported(f"name {name}: names that start with an underscore are reserved")
    circuit = Circuit(case["inputs"], style)
    env = _helpers(circuit)
    exec(compile(ast.fix_missing_locations(Rewrite().visit(tree)), "function.py", "exec"), env)
    bits, args = circuit.b.words[0], []
    fields = case.get("fields") or [case["inputs"]]
    if sum(fields) != case["inputs"]:
        raise ValueError(f"fields {fields} do not add up to {case['inputs']} inputs")
    for width in fields:
        args.append(Int(circuit, bits[:width], 0, (1 << width) - 1))
        bits = bits[width:]
    result = env["f"](*args)
    circuit.b.output(circuit.lift(result).word(case["outputs"]))
    graph = circuit.b.aig()
    circuit.b = None  # frees the truth tables now, the helpers keep circuit alive in a cycle
    return graph


def styles(config):
    """Every combination of the listed choices, in a fixed order."""
    if set(config) != set(STYLES):
        raise ValueError(f"config needs exactly these lists: {', '.join(STYLES)}")
    return [dict(zip(STYLES, choice)) for choice in itertools.product(*(config[k] for k in STYLES))]


def compile_case(case_dir, truth, config, out):
    """Write each distinct graph once and return the records, smallest first."""
    source = (case_dir / "function.py").read_text()
    case = json.loads((case_dir / "case.json").read_text())
    out.mkdir(parents=True)
    graphs = {}
    for style in styles(config):
        graph = build(source, case, style)
        temporary = out / "new.aig"
        graph.write(temporary)
        data = temporary.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in graphs:
            temporary.unlink()
            graphs[digest]["styles"].append(style)
            continue
        report = verify(data, truth, dimensions=(case["inputs"], case["outputs"]))
        if not report["equivalent"]:
            raise ValueError(f"style {style} differs from the truth table: {report['counterexample']}")
        name = f"{digest[:16]}.aig"
        temporary.rename(out / name)
        graphs[digest] = dict(file=name, sha256=digest, ands=report["ands"], depth=report["depth"], styles=[style])
    records = sorted(graphs.values(), key=lambda r: (r["ands"], r["depth"], r["sha256"]))
    shallowest = math.inf
    for record in records:
        record["pareto"] = record["depth"] < shallowest
        shallowest = min(shallowest, record["depth"])
    (out / "starts.json").write_text(json.dumps(records, indent=2) + "\n")
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in ("case", "truth", "config", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args(argv)
    records = compile_case(args.case, args.truth.read_bytes(), json.loads(args.config.read_text()), args.out)
    for record in records:
        if record["pareto"]:
            print(json.dumps({k: record[k] for k in ("file", "ands", "depth")} | record["styles"][0]))


if __name__ == "__main__":
    main()
