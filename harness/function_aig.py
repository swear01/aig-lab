"""Compile a task function into starting AIGs by running it on symbolic integers.

    python3 -m harness.function_aig --case data/baseline/ex274 --truth TRUTH \
        --config configs/baseline/function.json --out DIR

The Python function is executed once per style. Its integers become words of AIG
literals with a known value range, and every operator is replaced by a fixed circuit
template. Nodes that compute the same function of the inputs are merged while building.
Further graphs come from the truth table: shared cofactors, groups of inputs with few
classes (partition.py), linear sums (affine.py), rotations (symmetry.py) and products of input groups (flat.py).
overlay.py puts the cheapest parts of all graphs together. No LLM runs and random
choices have fixed seeds, so the same function, style and code always give the same file. Every graph is checked against the full truth table and
the run fails if one differs. starts.json lists the graphs and marks the Pareto front, triggers.json the
choices that built any graph.

Supported: + - * // % << >> & | ^ ~, comparisons, and/or/not, abs, isqrt, constant table
lookup, conditional expressions, and if statements that only assign local variables or
elements of lists, or return outside of loops. Loop bounds must not depend on the input. Anything else raises Unsupported.
"""

import argparse
import ast
import copy
from collections import deque
import hashlib
import heapq
import importlib.util
import itertools
import json
import math
import operator
from pathlib import Path
import re
import sys

from bench.verify import MAX_INPUTS, _order, _parse, truth_rows, verify
from harness import affine, flat, overlay, partition, symmetry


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

# timedN is a prefix adder shaped by the arrival of its operands. It may end up to N levels
# later than the fastest one and spends that time on fewer gates.
TIMED = {f"timed{n}": n for n in (0, 1, 2, 4, 6, 12)}
DIGITS = re.compile("[1-8](-[1-8])*")  # see _plan
FAR = 2  # a reciprocal with this many times the ANDs worth having is not refined
FOLD = 10  # most bits that a table of remainders reads
# Column heights that end the stages of a timed sum, by the name of the multiplier.
HEIGHTS = {"timed": (2, 3, 4, 6, 9, 13, 19), "timed5": (2, 3, 4, 5, 7, 10, 15)}
# Most bits in a low and in a high column when the high ones are folded back
CARRY_SAVE = {"1-1": (1, 1), "2-1": (2, 1), "2-2": (2, 2)}
STYLES = {
    "adder": (*aigwords.ADDERS, *TIMED),
    "multiplier": ("radix4", "greedy", "dadda", *HEIGHTS),
    "comparator": (*aigwords.COMPARATORS, "timed"),
    "square": ("pairs", "plain"),
    "quotient_bits": DIGITS,
    "root_bits": DIGITS,
    "multiples": ("shared", "direct"),
    "divisor": ("digits", "reciprocal"),  # for a constant one
    "residue": ("product", "folded"),  # with a reciprocal
    "modular": ("product", "logarithm"),  # a product modulo a prime, see Circuit._logarithm
    "exponent": ("onehot", "binary", "odd", "even"),  # the parts of a logarithm that are one-hot
    "inverse": ("table", "negated"),
    "operand": ("table", "halved"),
    "plane": ("trees", "shared"),
    "outer": ("late", "early"),
    "carry_save": ("none", *CARRY_SAVE),  # a remainder that is folded before it is added up, see Circuit._fold
    "exchange": ("select", "together"),  # the smaller and the larger of two words, see Circuit._exchange
    "chain": ("written", "blocks2", "blocks4", "timed"),
    "select": ("low", "high"),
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
    early = False  # build a gate again when the one with the same function is deeper

    def __init__(self, *widths):
        super().__init__(*widths)
        size = 1 << self.inputs
        self._all = (1 << size) - 1
        self._tables = [0]
        for i in range(self.inputs):  # input i is 0 for 2^i rows, then 1 for 2^i rows
            self._tables.append(self._all // ((1 << (2 << i)) - 1) * ((1 << (1 << i)) - 1) << (1 << i))
        self._known = {table: 2 * var for var, table in enumerate(self._tables)}
        self._mux = {}
        self._xors = {}
        self._leaves = {}
        self._ends = {}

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
        return self.gate(a, b) if lit is None or self.early else lit

    def gate(self, a, b):
        """An AND that stays as it is."""
        table = self.table(a) & self.table(b)
        lit = self.find(table)
        if lit is None or self.early and self.level(lit) > 1 + max(self.level(a), self.level(b)):
            lit = super().and_(a, b)
            if lit >> 1 == len(self._tables):
                self._tables.append(table)
            flip = table & 1
            self._known[table ^ self._all if flip else table] = lit ^ flip
        return lit

    def leaves(self, *literals):
        """(variables, flip) so that the XOR of the literals is the XOR of the variables and flip."""
        rest, flip = frozenset(), 0
        for lit in literals:
            more, turned = self._leaves.get(lit >> 1, (frozenset([lit >> 1]), 0))
            rest, flip = rest ^ more, flip ^ turned ^ lit & 1
        return rest, flip

    def regrouped_xor(self, a, b, block):
        """The XOR of all terms below a and b as a chain of blocks of this size. The prefixes
        of one written chain share these blocks."""
        rest, flip = self.leaves(a, b)

        def tree(terms):
            if len(terms) == 1:
                return 2 * terms[0]
            half = (len(terms) - 1) // block * block or 1 << ((len(terms) - 1).bit_length() - 1)
            return self.xor(tree(terms[:half]), tree(terms[half:]))
        return tree(sorted(rest)) ^ flip if rest else flip

    def timed_xor(self, a, b):
        """The XOR of all terms below a and b as early as their levels allow. Each split keeps the
        longest first part that still meets the time limit, so that prefixes share it."""
        rest, flip = self.leaves(a, b)

        def end(terms):
            if terms not in self._ends:
                self._ends[terms] = self.level(2 * terms[0]) if len(terms) == 1 else 2 + min(
                    max(end(terms[:k]), end(terms[k:])) for k in range(1, len(terms)))
            return self._ends[terms]

        def tree(terms, limit):
            if len(terms) == 1:
                return 2 * terms[0]
            half = next(k for k in reversed(range(1, len(terms)))
                        if max(end(terms[:k]), end(terms[k:])) <= limit - 2)
            return self.xor(tree(terms[:half], limit - 2), tree(terms[half:], limit - 2))
        terms = tuple(sorted(rest))
        return tree(terms, end(terms)) ^ flip if terms else flip

    def xor(self, a, b):
        p, q = self.table(a), self.table(b)
        # Leave one-gate results (an operand implies the other or its inverse) to and_.
        if self.find(p ^ q) is None and p & q and p & ~q and q & ~p and p | q != self._all:
            found = None
            for x, y in ((a, b), (b, a)):  # x ^ (g & (x ^ z)) selects z or x
                for g, h in itertools.permutations(self._gates.get(y >> 1, ()), 2):
                    pair = self._xors.get(g >> 1, ())
                    if x >> 1 in [p >> 1 for p in pair]:  # see mux: the result is a majority
                        other = pair[x >> 1 == pair[0] >> 1]
                        other ^= (pair[0] ^ pair[1] ^ other ^ x ^ g ^ 1) & 1  # x whenever g is 1
                        for same in (x, other):
                            size = len(self.leaves(h, same)[0])
                            if size <= 2 and size < len(self.leaves(h)[0]):
                                return self.mux(g, self.xor(h, same), x) ^ y & 1
                    z = self.find(self.table(h) ^ self.table(x))
                    if z is not None and found is None:
                        found = g, z, x, y & 1
            if found:
                return self.mux(*found[:3]) ^ found[3]
            rest, flip = self.leaves(a, b)
            if len(rest) == 2 and not {a >> 1, b >> 1} & rest:  # the other terms cancel
                a, b = (2 * var for var in sorted(rest))
                return self.xor(a, b) ^ flip
        new = len(self._tables)
        lit = super().xor(a, b)
        if lit >> 1 >= new:
            self._xors[lit >> 1] = a, b ^ lit & 1
            rest, flip = self.leaves(a, b)
            self._leaves[lit >> 1] = rest, flip ^ lit & 1
        return lit

    def add(self, a, b, carry_in=0, arch="ripple"):
        if arch == "ripple":
            return super().add(a, b, carry_in, arch)
        if arch in TIMED:
            return self._timed(a, b, carry_in, TIMED[arch])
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

    @staticmethod
    def earliest(gen, prop):
        """best[i][j]: earliest levels of (generate, propagate) for positions j to i, from the
        levels of the single positions."""
        n = len(gen)
        best = [[None] * (i + 1) for i in range(n)]
        for i in range(n):
            best[i][i] = gen[i], prop[i]
            for j in reversed(range(i)):
                best[i][j] = (
                    min(max(best[i][k][0], best[i][k][1] + 1, best[k - 1][j][0] + 1) + 1 for k in range(j + 1, i + 1)),
                    min(max(best[i][k][1], best[k - 1][j][1]) + 1 for k in range(j + 1, i + 1)) if j else 0)
        return best

    def _timed(self, a, b, carry_in, slack, total=True, limit=0):
        """Prefix adder. Every carry takes the smallest upper group that still meets the
        time limit, so late bits get a fast tree and early bits ripple."""
        n = len(a)
        half = [self.xor(x, y) for x, y in zip(a, b)]
        gen = [carry_in, *(self.and_(x, y) for x, y in zip(a, b))]  # position 0 is the carry in
        prop = [0, *(self.or_(x, y) for x, y in zip(a, b))]
        end = 0
        if carry_in < 2:  # a constant needs no position of its own
            end, gen[1] = 1, self.or_(gen[1], self.and_(prop[1], carry_in))
        best = self.earliest([self.level(g) for g in gen], [self.level(p) for p in prop])
        built = {}

        def group(i, j, limit, propagate):
            """Generate or propagate of positions j to i by the time limit, if that is possible."""
            if i == j:
                return (prop if propagate else gen)[i]
            limit = max(limit, best[i][j][propagate])
            lit = built.get((i, j, propagate))
            if lit is not None and self.level(lit) <= limit:
                return lit
            for k in reversed(range(j + 1, i + 1)):
                if propagate:
                    if max(best[i][k][1], best[k - 1][j][1]) < limit:
                        lit = self.and_(group(i, k, limit - 1, 1), group(k - 1, j, limit - 1, 1))
                        break
                elif max(best[i][k][0], best[i][k][1] + 1, best[k - 1][j][0] + 1) < limit:
                    low = group(k - 1, j, limit - 2, 0)
                    # half serves as well as prop and its AND is part of the sum bit
                    p = half[i - 1] if k == i and self.level(half[i - 1]) <= limit - 2 else group(i, k, limit - 2, 1)
                    lit = self.or_(group(i, k, limit - 1, 0), self.and_(p, low))
                    break
            built[i, j, propagate] = lit
            return lit

        # The sum bits set the limit. A carry out that needs longer gets its own earliest level.
        last = max(max(best[i][min(i, end)][0], self.level(half[i])) + 2 for i in range(n)) + slack
        last = max(last, limit)
        carries = [carry_in] * (n + 1)
        if not total:
            return None, group(n, end, 0, 0)
        for i in reversed(range(1, n + 1)):
            carries[i] = group(i, end, last - 2, 0)
        return [self.xor(h, c) for h, c in zip(half, carries)], carries[n]

    def carry(self, a, b, carry_in=0):
        """The carry out of a + b + carry_in as early as the levels of the operands allow."""
        return self._timed(a, b, carry_in, 0, False)[1]

    def less(self, a, b, signed=False, arch="ripple", borrow=0):
        """1 when a < b + borrow. Only the ripple comparator takes a borrow."""
        if arch == "timed":
            if signed:
                a, b = [*a[:-1], a[-1] ^ 1], [*b[:-1], b[-1] ^ 1]
            return self.carry(a, self.invert(b), 1) ^ 1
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
        if select == 0 or then == other:
            return other
        p, q = self._xors.get(select >> 1, (0, 0))  # a majority when select is p ^ q
        for low, high, y in ((other, then, q), (then, other, q ^ 1)) if p else ():
            if low >> 1 in (p >> 1, y >> 1):
                flip = low ^ (p if low >> 1 == p >> 1 else y)
                return self.or_(self.and_(p ^ flip, y ^ flip), self.and_(self.or_(p ^ flip, y ^ flip), high))
        x, y = self._split(then), self._split(other)
        if x and y and x == (y[0], y[2], y[1]):  # one swap instead of two in a row
            return self.mux(self.xor(select, x[0]), x[2], x[1])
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
        self.compared = None  # (x, y) when self is 1 for x < y and 0 for x > y

    def __bool__(self):
        raise Unsupported("the input decides a loop, a slice or another native Python branch")

    def __index__(self):
        raise Unsupported("a value that depends on the input is used as a native index or range")

    def word(self, width):
        return self.c.b.extend(self.bits, width, self.low < 0)


class Product(Int):
    """A product of factors that cannot be negative. It is only built when its bits are read."""

    def __init__(self, circuit, x, y):
        self.c, self.low, self.high = circuit, x.low * y.low, x.high * y.high
        self.origin = self.compared = None
        self.pair, self.built = (x, y), None

    @property
    def bits(self):
        if self.built is None:
            self.built = self.c.lift(self.c.multiply(*self.pair)).word(_width(self.low, self.high))
        return self.built

    def factors(self):
        return [f for x in self.pair for f in (x.factors() if isinstance(x, Product) else [x])]


class Comparison(Int):
    """The bit x < y, or its inverse for which x and y are given in the other order. Ties do not matter to an
    exchange of x and y."""

    def __init__(self, circuit, x, y, build):
        self.c, self.low, self.high, self.origin, self.compared, self.build, self.built = circuit, 0, 1, None, (x, y), build, None

    @property
    def bits(self):
        if self.built is None:
            self.built = [self.build()]
        return self.built

    def inverse(self):
        x, y = self.compared
        return Comparison(self.c, y, x, lambda: self.bits[0] ^ 1)


def _not(value):
    return value.inverse() if isinstance(value, Comparison) else 1 - value


def _prime(p):
    return p > 1 and all(p % d for d in range(2, math.isqrt(p) + 1))


def _coprime(n):
    """The prime powers whose product is n."""
    parts, d = [], 2
    while n > 1:
        part = 1
        while n % d == 0:
            part, n = part * d, n // d
        parts, d = parts + [part] * (part > 1), d + 1
    return parts


def _logs(p):
    """The logarithms modulo the prime p to the least base that reaches every residue but 0."""
    for g in range(1, p):
        logs, value = {}, 1
        while value not in logs:
            logs[value] = len(logs)
            value = value * g % p
        if len(logs) == p - 1:
            return logs


def _plan(choice, count):
    """Digit sizes for count result bits. "3-2" is a first digit of 3 bits and then 2 bits each;
    a plain number leaves what does not divide evenly to the first digit."""
    if isinstance(choice, int):
        first, *rest = [(count - 1) % choice + 1, choice]
    else:
        first, *rest = map(int, choice.split("-"))
        rest = rest or [first]
    plan = [min(first, count)]
    while sum(plan) < count:
        plan.append(min(rest[min(len(plan), len(rest)) - 1], count - sum(plan)))
    return plan


def _signed_digits(value):
    """(position, sign) of the fewest signed powers of two that add up to value."""
    digits, k = [], 0
    while value:
        if value & 1:
            sign = 2 - (value & 3)
            digits.append((k, sign))
            value -= sign
        value, k = value >> 1, k + 1
    return digits


def _reduce(columns, heights, slow, level, cell):
    """Add up the bits of equal weight until two rows are left, over stages that end at these
    heights. cell(x, y, z, fast) gives sum and carry of two or three bits, the earliest first.
    Return (rows, number of cells)."""
    columns, count = [list(column) for column in columns], 0
    heights = [*heights, *range(heights[-1] + 1, 1 + max(map(len, columns)))]
    while (tallest := max(map(len, columns))) > 2:
        target = max(h for h in heights if h < tallest)
        after = [[] for _ in range(len(columns) + 1)]
        for i, column in enumerate(columns):
            column.sort(key=level, reverse=True)
            while len(column) > 1 and (excess := len(column) + len(after[i]) - target) > 0:
                x, y = column.pop(), column.pop()
                z = column.pop() if excess > 1 and column else None
                total, carry = cell(x, y, z, count not in slow)
                count += 1
                after[i].append(total)
                after[i + 1].append(carry)
            after[i].extend(column)
        columns = after[:-1]
    return [[column[k] if len(column) > k else None for column in columns] for k in (0, 1)], count


def _width(low, high):
    if low < 0:
        return max((-low - 1).bit_length(), high.bit_length() if high > 0 else 0) + 1
    return max(1, high.bit_length())


class Style(dict):
    """The choices of one style, which notes the ones that were looked up."""

    def __init__(self, style):
        super().__init__(style)
        self.used = {}

    def __getitem__(self, name):
        self.used[name] = super().__getitem__(name)
        return self.used[name]


class Circuit:
    def __init__(self, inputs, style):
        self.b = Builder(inputs)
        self.style = style
        self.exchanged = {}

    def used(self, name):
        """The choice that was looked up before, or None."""
        return getattr(self.style, "used", {}).get(name)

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

    def exact(self, x):
        """x with the smallest and the largest value that it really takes."""
        def extreme(largest):
            rows, value = self.b._all, 0
            for i in reversed(range(len(x.bits))):
                sign = x.low < 0 and i == len(x.bits) - 1
                ones = self.b.table(x.bits[i])
                want = ones if largest != sign else ones ^ self.b._all
                bit = (want == ones) == bool(rows & want)
                rows = rows & want or rows
                value += (-1 if sign else 1) * bit << i
            return value
        return self.lift(self.make(x.bits, extreme(False), extreme(True)))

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
        kind = self.style["multiplier"]
        if kind in HEIGHTS and adder in TIMED:
            return self._timed_columns(columns, HEIGHTS[kind], TIMED[adder])
        if kind == "dadda" or kind in HEIGHTS:
            return b._reduce(columns, "dadda", adder)
        if adder == "ripple":
            return self._greedy(columns, 1)[0]
        return b.add(*self._greedy(columns, 2), arch=adder)[0]

    def _greedy(self, columns, keep):
        """Two rows with the sum of the columns, at most keep bits high. Full adders take the
        three earliest bits of a column first."""
        b, rows = self.b, ([], [])
        for i, column in enumerate(columns):  # add the three earliest bits first
            while len(column) > keep:
                column.sort(key=b.level, reverse=True)
                total, carry = self._cell(column.pop(), column.pop(), column.pop() if column else 0, False)
                column.append(total)
                if carry and i + 1 < len(columns):
                    columns[i + 1].append(carry)
            for row in rows:
                row.append(column.pop() if column else 0)
        return rows

    def _cell(self, x, y, z, fast):
        """Sum and carry of two or three bits. x and y should be the earliest.
        The fast carry costs nothing more when x is the constant 1."""
        b = self.b
        half, z = b.xor(x, y), z or 0
        return b.xor(half, z), b.or_(b.and_(x, y), b.and_(b.or_(x, y) if fast or x == 1 else half, z))

    def _timed_columns(self, columns, heights, slack):
        """Dadda's reduction, planned on levels alone before a gate is built. All full adders
        start with the fast carry, which costs one gate more. Each one that the time limit of
        the whole sum does not need goes back. The adder gets the time that is left."""
        b = self.b
        levels = [[-1 if t == 1 else b.level(t) for t in column] for column in columns]

        def cell(x, y, z, fast):  # -1 stands for the constant 1
            if x < 0:
                return (y, y) if z is None else (max(y, z) + 2, max(y, z) + 1)
            half = max(x, y) + 2
            if z is None:
                return half, half - 1
            return max(half, z) + 2, max(max(x, y) + 1 if fast else half, z) + 2

        def end(slow):
            rows, count = _reduce(levels, heights, slow, lambda t: t, cell)
            gen, prop, half = [0], [0], []
            for x, y in zip(*rows):
                both = x is not None and y is not None
                late = max(x or 0, y or 0)
                gen.append(late + 1 if both else 0)
                prop.append(late + both)
                half.append(late + 2 * both)
            best = b.earliest(gen, prop)
            return max(max(best[i][min(i, 1)][0], h) + 2 for i, h in enumerate(half)), count

        limit, count = end(())
        limit, plans = limit + slack, []
        for order in range(count), reversed(range(count)):
            slow = set()
            for i in order:
                slow.add(i)
                if end(slow)[0] > limit:
                    slow.remove(i)
            plans.append(slow)
        slow = max(plans, key=len)

        b.early = True
        rows = _reduce(columns, heights, slow, lambda t: -1 if t == 1 else b.level(t), self._cell)[0]
        total = b._timed(*([t or 0 for t in row] for row in rows), 0, 0, limit=limit)[0]
        b.early = False
        return total

    def mul(self, x, y):
        return self.multiply(x, y) if x.low < 0 or y.low < 0 or 0 in (x.high, y.high) or (
            x.low == x.high and y.low == y.high) else Product(self, x, y)

    def multiply(self, x, y):
        b = self.b
        if x.bits == y.bits and (x.low < 0) == (y.low < 0):
            x = self.lift(self.abs(x))
            n = len(x.bits)
            columns = [[] for _ in range(2 * n)]
            near = 2 if self.style["square"] == "pairs" else 1
            for i in range(n):  # x_i x_j and x_j x_i are one term of twice the weight
                low = x.bits[i - 1] if i and near == 2 else 0
                columns[2 * i].append(b.and_(x.bits[i], low ^ 1))  # a + ab = 2ab + a(1 - b)
                if low:
                    columns[2 * i + 1].append(b.and_(x.bits[i], low))
                for j in range(i + near, n):
                    columns[i + j + 1].append(b.and_(x.bits[i], x.bits[j]))
            return self.make(self._columns(columns), x.low ** 2, x.high ** 2)
        if x.low == x.high:
            x, y = y, x
        if y.low == y.high and y.low > 0 and y.low.bit_count() <= 2:  # at most one addition
            low, high = (y.low & -y.low).bit_length() - 1, y.low.bit_length() - 1
            product = self.shift(x, self.lift(low), False)
            return product if low == high else self.add(
                self.lift(product), self.lift(self.shift(x, self.lift(high), False)))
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

    def _digit(self, rest, multiples, last):
        """(bits of the largest m with multiples[m] <= rest, rest minus that multiple). All
        multiples are tried at once. multiples[0] is 0. The last call skips the rest."""
        b, adder = self.b, self.style["adder"]
        size = max(len(rest), *(len(m) for m in multiples))
        rest = b.extend(rest, size)
        if len(multiples) == 2:
            fits, rest = self._take(rest, b.extend(multiples[1], size), last)
            return [fits], rest
        fits, left = [1], [rest]
        for m in multiples[1:]:
            if last:
                fits.append(b.less(rest, b.extend(m, size), arch=self.style["comparator"]) ^ 1)
            else:
                less, borrow = b.sub(rest, b.extend(m, size), adder)
                fits.append(borrow ^ 1)
                left.append(less)
        return self._pick(fits, left, last)

    def _pick(self, fits, left, last):
        b = self.b

        if len(fits) >= 8:
            # fits[i] means digit >= i. Bit k is set on alternate intervals
            # of length 2^k. Unit intervals also select the remainder.
            ends = fits + [0]
            bits = []
            for k in range(len(fits).bit_length() - 1):
                step = 1 << k
                bits.append(b.any_(b.and_(fits[i], ends[i + step] ^ 1)
                                   for i in range(step, len(fits), 2 * step)))
            if last:
                return bits, None
            enables = [b.and_(fit, ends[i + 1] ^ 1) for i, fit in enumerate(fits)]
            return bits, [b.any_(b.and_(e, x) for e, x in zip(enables, column))
                          for column in zip(*left)]

        def pick(low, high):  # low <= m < high, so fits[middle] is the next bit of m
            if high - low == 1:
                return [], None if last else left[low]
            middle = (low + high) // 2
            (bits0, left0), (bits1, left1) = pick(low, middle), pick(middle, high)
            bits = b.mux_word(fits[middle], bits1, bits0) if bits0 else []
            return [*bits, fits[middle]], None if last else b.mux_word(fits[middle], left1, left0)
        return pick(0, len(fits))

    def _multiples(self, x, count):
        """The words 0, x, 2x, ... as Ints."""
        words = [self.lift(0), x]
        for m in range(2, count):
            words.append(self.lift(self.shift(words[m // 2], self.lift(1), False) if m % 2 == 0
                                   else self.add(words[m - 1], x)))
        return words[:count]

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
        if y.low == y.high and y.low > 0:
            # A quotient of 0 or 1 is no reason to try both ways, but it follows the choice made for others.
            if self.used("carry_save") not in (None, "none"):
                way = "reciprocal"  # folded remainders do not go with every kind of digits
            else:
                way = self.style["divisor"] if x.high >= 2 * y.low else self.style.get("divisor")
            if way != "digits":
                return self._constant_divmod(x, y.low, remainder)
        bits, quotient, rest = x.bits, [], [0] * len(y.bits)
        plan = _plan(self.style["quotient_bits"], len(bits))
        direct = self.style["multiples"] == "direct"
        multiples = [y] * (1 << max(plan)) if direct else self._multiples(y, 1 << max(plan))
        for take in plan:
            last = take == len(bits) and not remainder
            if direct and take > 1:
                digit, rest = self._direct([*bits[-take:], *rest], y, take, 0, lambda c: 0, last)
            else:
                digit, rest = self._digit([*bits[-take:], *rest], [m.bits if k else [0] for k, m in enumerate(multiples[:1 << take])], last)
            bits, quotient, rest = bits[:-take], [*digit, *quotient], (rest or [])[:len(y.bits)]
        # Division by zero has no Python value. Its bits only survive if the function lets them.
        return (self.make(quotient, 0, x.high // max(1, y.low)),
                self.make(rest, 0, min(x.high, max(0, y.high - 1))))

    def mod(self, x, y):
        if isinstance(x, Product) and y.low == y.high and 3 < y.low < 1 << FOLD and x.high >= y.low and _prime(y.low):
            factors = [f for f in x.factors() if f.low < f.high]
            if len(factors) > 1 and self.style["modular"] == "logarithm":
                return self._logarithm(x.factors(), y.low)
        if x.low >= 0 and y.low == y.high and y.low & y.low - 1 and x.high >= 4 * y.low and y.low > 0:
            limits = "none" if self.used("divisor") == "digits" else self.style["carry_save"]
            if limits != "none":
                return self._fold(x, y.low, *CARRY_SAVE[limits])
        return self.divmod(x, y)[1]

    def _fold(self, x, d, low, high):
        """x modulo d. The bits of x, or the partial products of a product, stay apart in columns. Those above
        d go back to the lower columns as what they are worth modulo d. One adder takes the sum in the end."""
        b, adder, n = self.b, self.style["adder"], d.bit_length()
        if isinstance(x, Product) and x.built is None and x.pair[0].low < x.pair[0].high and x.pair[1].low < x.pair[1].high:
            left, right = x.pair[0].bits, x.pair[1].bits
            columns = [[] for _ in range(len(left) + len(right))]
            for i, s in enumerate(left):
                for j, t in enumerate(right):
                    columns[i + j].append(b.and_(s, t))
        else:
            columns = [[t] for t in x.bits]

        def compress(limits):
            for k, limit in enumerate(limits):
                column = columns[k]
                while len(column) > limit:
                    column.sort(key=b.level, reverse=True)
                    z = column.pop(-3) if len(column) > max(2, limit + (limit > 1)) else None
                    total, carry = self._cell(column.pop(), column.pop(), z, adder != "ripple")
                    column.append(total)
                    if carry:
                        if k + 1 == len(columns):
                            columns.append([])
                        columns[k + 1].append(carry)

        excess = 0  # the columns add up to this much more than x, modulo d
        most = sum(len(column) << k for k, column in enumerate(columns))
        while most >= 9 * d:
            compress([low] * n + [high] * (len(columns) - n))
            compress([low] * n + [high] * (len(columns) - n))  # the columns that the carries added
            folded = columns[:n] + [[]]
            for k in range(n, len(columns)):
                worth = pow(2, k, d)
                digits = min(((_signed_digits(abs(v)), v < 0) for v in (worth, worth - d)), key=lambda t: len(t[0]))
                for t in columns[k]:
                    for i, sign in digits[0]:
                        negative = (sign < 0) != digits[1]
                        folded[i].append(t ^ negative)
                        excess += negative << i  # -t = (1 - t) - 1
            columns = [[t for t in column if t] for column in folded]
            now = sum(len(column) << k for k, column in enumerate(columns))
            if now >= most:
                low = high = 1  # fewer bits before the next round
            most = now
        columns.append([])
        width = most.bit_length()
        columns = (columns + [[]] * width)[:width]
        total = self.exact(Int(self, self._columns(columns), 0, (1 << width) - 1))
        excess %= d
        first, last = (total.low - excess) // d, (total.high - excess) // d
        size = len(total.bits) + 1
        fits, left = [1], []
        for q in range(first, last + 1):
            start = b.constant((excess + q * d) % (1 << size), size)
            word = b.extend(total.bits, size)
            if q > first:
                fits.append(b.less(word, start, arch=self.style["comparator"]) ^ 1)
            left.append(b.sub(word, start, adder)[0][:n])

        def pick(low, high):
            middle = (low + high) // 2
            return left[low] if high - low == 1 else b.mux_word(fits[middle], pick(middle, high), pick(low, middle))
        return self.make(pick(0, len(fits)), 0, d - 1)

    def _logarithm(self, factors, p):
        """The product of the factors modulo the prime p. Every other residue than 0 is a power of one base,
        so the exponents are looked up, added modulo p - 1 and turned back into a residue. Each coprime
        part of p - 1 is added on its own: as one wire for each value, or as a binary number.
        Half of p - 1 more in an exponent changes the sign. "negated" keeps the sign apart, which halves the table
        back and the part that is a power of two. "halved" first makes every operand even."""
        b, logs, constant, words = self.b, _logs(p), 1, {}
        for x in factors:
            if x.low == x.high:
                constant = constant * x.low % p
            else:
                words.setdefault(tuple(x.bits), [x, 0])[1] += 1
        if not constant:
            return 0
        form, signed = self.style["exponent"], self.style["inverse"] == "negated"
        whole = _coprime(p - 1)  # the power of two comes first
        parts = [m for m in (whole[0] // (1 + signed), *whole[1:]) if m > 1]
        single = [form == "onehot" or form == ("odd" if m % 2 else "even") for m in parts]
        halved = signed and self.style["operand"] == "halved"
        sign, valid, terms = 0, [], [[] for _ in parts]
        for i, (x, times) in enumerate(words.values()):
            if len(x.bits) > FOLD:
                x = self.lift(self.divmod(x, self.lift(p))[1])
            offset = 0 if i else logs[constant]
            values = {v: v % p for v in range(x.low, x.high + 1)}
            zero = 0 in values.values()
            if halved and len(x.bits) > 2 and x.high < 2 * p:
                pairs, flip = self._halve(x, p)
                sign = b.xor(sign, flip) if times % 2 else sign
                step = len(pairs[0])
                values = {v: 2 * v % p for v in range((max(x.high, p) >> 1) + 1)}
            else:
                pairs, step = [[t ^ 1, t] for t in x.bits], 2

            def table(size, entry, free=False):
                """The entry for the residue of each index. That of 0 is 0 or free."""
                def value(index):
                    r = values.get(sum(digit * step ** k for k, digit in enumerate(index)))
                    return None if r is None or r == 0 and free else 0 if r == 0 else entry(logs[r] * times + offset)
                return self._plane(pairs, value, size)

            for column, m, alone in zip(terms, parts, single):
                column.append(table(m, lambda log: 1 << log % m) if alone else
                              table((m - 1).bit_length(), lambda log: log % m, True))
            if signed:
                sign = b.xor(sign, table(1, lambda log: log % whole[0] >= whole[0] // 2, True)[0])
            for v, r in values.items():
                if zero and not r:  # 0 has no logarithm
                    valid.append(b.all_(wires[v // step ** k % step] for k, wires in enumerate(pairs)) ^ 1)
        vectors, meaning = [], []
        for k, (column, m, alone) in enumerate(zip(terms, parts, single)):
            while len(column) > 1:
                column.sort(key=lambda word: max(map(b.level, word)), reverse=True)
                word, carry = self._add_modulo(column.pop(), column.pop(), m, alone)
                column.append(word)
                if signed and m % 2 == 0:
                    sign = b.xor(sign, carry)
            if alone:
                vectors.append(column[0])
                meaning.append((k, 1))
            else:
                for i, t in enumerate(column[0]):
                    vectors.append([t ^ 1, t])
                    meaning.append((k, 1 << i))
        powers = {tuple(log % m for m in parts): r for r, log in logs.items()
                  if not signed or log % whole[0] < whole[0] // 2}

        def value(index):
            sums = [0] * len(parts)
            for i, (k, weight) in zip(index, meaning):
                sums[k] += i * weight
            if any(t >= m and m & m + 1 for t, m in zip(sums, parts)):
                return None  # only a sum modulo 2^k - 1 can be written in two ways
            return powers[tuple(t % m for t, m in zip(sums, parts))]
        size = (p - 1).bit_length()
        result = self._plane(vectors, value, size, () if signed else valid)
        if signed:
            negative = b.sub(b.constant(p, size), result, self.style["adder"])[0]
            result = [b.all_([t, *valid]) for t in b.mux_word(sign, negative, result)]
        return self.make(result, 0, p - 1)

    def _halve(self, x, p):
        """An odd x becomes |p - x|. Return half of that as a low and a high digit, each as one wire for each
        value, and 1 when the sign changed. A subtraction from a constant only permutes such wires."""
        b, odd, bits, c = self.b, x.bits[0], x.bits[1:], p >> 1
        cut = len(bits) // 2
        step, count = 1 << cut, 1 << len(bits) - cut
        low, high = b.decode(bits[:cut]), b.decode(bits[cut:])
        c_low, c_high = c % step, c // step
        less, more = b.any_(low[:c_low]), b.any_(low[c_low + 1:])
        above = b.any_([*high[c_high + 1:], b.and_(high[c_high], more)] if c_high < count else [])
        below = b.and_(odd, above ^ 1)
        above = b.and_(odd, above)
        ways = [(b.and_(below, more ^ 1), lambda i: c_high - i), (b.and_(below, more), lambda i: c_high - 1 - i),
                (b.and_(above, less ^ 1), lambda i: c_high + i), (b.and_(above, less), lambda i: c_high + 1 + i)]

        def digit(wires, ways, i):
            found = {i: [odd ^ 1]}
            for select, source in ways:
                if 0 <= source(i) < len(wires):
                    found.setdefault(source(i), []).append(select)
            return b.any_(b.and_(b.any_(selects), wires[k]) for k, selects in found.items())
        top = max(count, c_high + 1)
        return [[digit(low, [(below, lambda i: (c_low - i) % step), (above, lambda i: (c_low + i) % step)], i)
                 for i in range(step)], [digit(high + [0] * (top - count), ways, i) for i in range(top)]], below

    def _add_modulo(self, x, y, m, alone):
        """(x + y modulo m, 1 when that is less than the sum). The second value is right for powers of two only."""
        b = self.b
        if alone:
            pairs = [[b.and_(x[i], y[(k - i) % m]) for i in range(m)] for k in range(m)]
            carry = b.any_(t for k, row in enumerate(pairs) for t in row[k + 1:]) if m % 2 == 0 else 0
            return [b.any_(row) for row in pairs], carry
        adder = self.style["adder"]
        total, carry = b.add(x, y, arch=adder)
        if m & m - 1 == 0:
            return total, carry
        if m & m + 1 == 0:  # the carry out counts as one, and m itself stands for 0
            return b.add(total, [0] * len(x), carry)[0] if adder == "ripple" else b.add(x, y, carry, adder)[0], 0
        total = [*total, carry]
        less, borrow = b.sub(total, b.constant(m, len(total)), adder)
        return b.mux_word(borrow, total, less)[:len(x)], 0

    def _plane(self, vectors, value, size, valid=(), least=None):
        """A table of size bits as ORs of ANDs. One literal of each vector is 1 and their positions select
        the entry, where None is free. The result is 0 when a literal of valid is 0.
        For two vectors, least(i, k) may give 1 when the position in vector i is k or a later one."""
        b = self.b
        order = sorted(range(len(vectors)), key=lambda i: max(map(b.level, vectors[i])), reverse=self.style["outer"] == "early")
        total = math.prod(map(len, vectors))
        cut = min(range(1, len(order) + 1), key=lambda k: abs(
            math.log(math.prod(len(vectors[i]) for i in order[:k]) ** 2 / total)))

        def cross(chosen):
            if not chosen:
                return [((), 1)]
            if len(chosen) == 1:
                return [(((chosen[0], i),), t) for i, t in enumerate(vectors[chosen[0]])]
            half = len(chosen) // 2
            low, high = cross(chosen[:half]), cross(chosen[half:])
            return [(i + j, b.and_(s, t)) for i, s in low for j, t in high]
        inner, outer = cross(order[:cut]), cross(order[cut:])
        entries = [[value([i for _, i in sorted(p + q)]) for q, _ in inner] for p, _ in outer]
        rows = {}  # the ORs of the inner literals, each with the outer literals it serves
        for bit in range(size):
            for (_, t), row in zip(outer, entries):
                ones = frozenset(j for j, v in enumerate(row) if v is not None and v >> bit & 1)
                zeros = frozenset(j for j, v in enumerate(row) if v is not None and not v >> bit & 1)
                if ones:
                    key = (frozenset(), 1) if not zeros else (ones, 0) if len(ones) <= len(zeros) else (zeros, 1)
                    rows.setdefault(key, [[] for _ in range(size)])[bit].append(t)
        if self.style["plane"] == "thresholds":
            sums = {ones: self._intervals(ones, [t for _, t in inner], lambda k: least(order[0], k)) for ones, _ in rows}
        else:
            sums = self._sums({ones for ones, _ in rows}, [t for _, t in inner])
        def chosen(selects):
            if self.style["plane"] != "thresholds":
                return b.any_(selects)
            place = {t: k for k, (_, t) in enumerate(outer)}
            return self._intervals({place[t] for t in selects}, [t for _, t in outer], lambda k: least(order[1], k))
        terms = [[] for _ in range(size)]
        for (ones, flip), uses in rows.items():
            for bit, selects in enumerate(uses):
                if selects:
                    terms[bit].append(b.and_(chosen(selects), sums[ones] ^ flip))
        return [b.all_([b.any_(t), *valid]) for t in terms]

    def _intervals(self, places, literals, least):
        """The OR of the literals at these places, where a run of three or more takes two thresholds."""
        b, terms, places = self.b, [], sorted(places)
        for _, run in itertools.groupby(enumerate(places), lambda item: item[1] - item[0]):
            run = [k for _, k in run]
            if len(run) < 3:
                terms += [literals[k] for k in run]
            else:
                terms.append(b.and_(least(run[0]), least(run[-1] + 1) ^ 1))
        return b.any_(terms)

    def _sums(self, sets, literals):
        """The OR of the literals in each set. When shared, the pair that is in most sets is built first."""
        b, literals = self.b, list(literals)
        if self.style["plane"] == "blocks":
            # Equal subsets inside a fixed block share their OR tree by hashing.
            # The dictionary of such subsets grows exponentially with block size.
            width = max(1, len(sets).bit_length())
            def blocked(s):
                groups = itertools.groupby(sorted(s), lambda i: i // width)
                return b.any_(b.any_(literals[i] for i in group) for _, group in groups)
            return {s: blocked(s) for s in sorted(sets, key=sorted)}
        work = {s: set(s) for s in sorted(sets, key=sorted)}
        if self.style["plane"] == "shared":
            while True:
                count = {}
                for s in work.values():
                    for pair in itertools.combinations(sorted(s), 2):
                        count[pair] = count.get(pair, 0) + 1
                best = min(count, key=lambda q: (-count[q], max(b.level(literals[i]) for i in q), q), default=None)
                if best is None or count[best] < 2:
                    break
                literals.append(b.or_(*(literals[i] for i in best)))
                for s in work.values():
                    if s.issuperset(best):
                        s.difference_update(best)
                        s.add(len(literals) - 1)
        return {s: b.any_(literals[i] for i in left) for s, left in work.items()}

    def _constant_divmod(self, x, d, remainder):
        """The quotient is the top of a product with a rounded reciprocal. The remainder is x minus d times
        that, on the bits it can have, or comes from tables: they replace the high bits of x by what those
        leave modulo d, until one table can finish."""
        if x.high < d:
            return 0, x
        quotient = self._reciprocal(x, d)
        if not remainder:
            return quotient, 0
        if self.used("carry_save") not in (None, "none") or self.style["residue"] == "product":
            return quotient, self._less_multiple(x, d, quotient)
        rest = x
        while len(rest.bits) > FOLD:
            low = max(d.bit_length(), len(rest.bits) - FOLD)
            kept = self.lift(self.make(rest.bits[:low], 0, (1 << low) - 1))
            high = self.lift(self.make(rest.bits[low:], 0, rest.high >> low))
            folded = self.lift(self.add(kept, self.lift(self.lookup([(v << low) % d for v in range(high.high + 1)], high))))
            if folded.high >= rest.high:  # the divisor is too wide for this
                return quotient, self._less_multiple(rest, d, self._reciprocal(rest, d))
            rest = folded
        return quotient, self.lookup([v % d for v in range(rest.high + 1)], rest)

    def _reciprocal(self, x, d):
        def factor(k):  # floor(x r / 2^k) is exact when the excess of r stays below one part in x.high
            r = -(-(1 << k) // d)
            return r if (r * d - (1 << k)) * x.high < 1 << k else None
        least = next(k for k in itertools.count() if factor(k))
        k = min((k for k in range(least, least + 4) if factor(k)), key=lambda k: (len(_signed_digits(factor(k))), k))
        return self.make(self._scaled([(x.bits, factor(k))], (x.high * factor(k)).bit_length())[k:], 0, x.high // d)

    def _less_multiple(self, x, d, quotient):
        """x - d quotient, known to be below d."""
        terms = (x.bits, 1), (self.lift(quotient).bits, -d)
        return self.make(self._scaled(terms, (d - 1).bit_length()), 0, d - 1)

    def _scaled(self, terms, width):
        """The sum of word times constant over the terms, modulo 2^width."""
        columns, constant = [[] for _ in range(width)], 0
        for bits, factor in terms:
            for k, sign in _signed_digits(abs(factor)):
                negative = (sign < 0) != (factor < 0)
                if negative:  # -w = ~w + 1 - 2^n for n bits
                    constant += 1 - (1 << len(bits)) << k
                for column, bit in zip(columns[k:], bits):
                    column.append(bit ^ negative)
        return self._columns(columns, constant % (1 << width))

    def isqrt(self, x):
        if x.low < 0:
            raise Unsupported("isqrt needs an operand that cannot be negative")
        b, adder, n = self.b, self.style["adder"], (len(x.bits) + 1) // 2
        if self.style["root_bits"] != 1:
            return self.make(self._isqrt(x, self.style["root_bits"]), math.isqrt(x.low), math.isqrt(x.high))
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

    def _direct(self, rest, x, take, up, square, last):
        """_digit for the multiples (c x << up) + square(c). Each is taken from the rest in one
        carry-save sum with one adder, so x may arrive late."""
        b = self.b
        size = max(len(rest), len(x.bits) + up + take)
        rest = b.extend(rest, size)
        fits, left = [1], [rest]
        for c in range(1, 1 << take):
            columns, constant = [[t] for t in rest] + [[]], -square(c)
            for k, sign in _signed_digits(c):
                word = b.extend([0] * (k + up) + x.bits, size + 1)
                if sign > 0:  # -w = ~w + 1 modulo 2^(size + 1)
                    word, constant = b.invert(word), constant + 1
                for column, bit in zip(columns, word):
                    column.append(bit)
            # The top bit is the borrow: a multiple never exceeds 2^size.
            for i in range(size + 1):
                columns[i] = [t for t in columns[i] if t] + [1] * (constant >> i & 1)
            total, _ = b.add(*self._greedy(columns, 2), arch=self.style["adder"])
            fits.append(total[-1] ^ 1)
            left.append(total[:size])
        return self._pick(fits, left, last)

    def _isqrt(self, x, step):
        """Root bits of x, step bits at a time. With root r so far, digit c fits when
        2^(step + 1) c r + c^2 is at most the rest. The first digit compares with constants."""
        bits, root, rest = [*x.bits, 0][:(len(x.bits) + 1) // 2 * 2], [], []
        for take in _plan(step, len(bits) // 2):
            known = self.lift(self.make(root or [0], 0, (1 << len(root)) - 1))
            if root and take > 1 and self.style["multiples"] == "direct":
                digit, rest = self._direct([*bits[-2 * take:], *rest], known, take, take + 1, lambda c: c * c, 2 * take == len(bits))
                bits, root = bits[:-2 * take], [*digit, *root]
                rest = (rest or [])[:len(root) + 1]
                continue
            multiples = []
            for c, m in enumerate(self._multiples(known, 1 << take)):
                shifted = self.shift(m, self.lift(take + 1), False)
                multiples.append(self.lift(self.add(self.lift(shifted), self.lift(c * c))).bits)
            digit, rest = self._digit([*bits[-2 * take:], *rest], multiples, 2 * take == len(bits))
            bits, root = bits[:-2 * take], [*digit, *root]
            rest = (rest or [])[:len(root) + 1]  # at most twice the root
        return root

    # Logic, comparison and selection

    def bitwise(self, gate, left, right):
        self.b.merge = True
        try:
            return [gate(p, q) for p, q in zip(left, right)]
        finally:
            self.b.merge = False

    def xor(self, x, y):
        chain = self.style["chain"]
        gate = {"written": self.b.xor, "timed": self.b.timed_xor}.get(chain) or (
            lambda p, q: self.b.regrouped_xor(p, q, {"blocks2": 2, "blocks4": 4}[chain]))
        return self.logic(x, y, gate, "xor")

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
        return self._comparison(x, y, lambda: self.b.less(x.word(width), y.word(width), signed, self.style["comparator"]))

    def _comparison(self, x, y, build):
        """An Int that is only built when its bits are read, since an exchange may do without it."""
        return Comparison(self, x, y, build)

    def _exchange(self, x, y):
        """(smaller, larger) of two words. They are compared and sorted in one pass from the highest bit, so the
        early high bits do not wait for the low ones. One flag for each word says that it is ahead so far."""
        key = tuple(x.bits), x.low, x.high, tuple(y.bits), y.low, y.high
        if key not in self.exchanged:
            b, first, second, low, high = self.b, 0, 0, [], []
            signed = x.low < 0 or y.low < 0
            width = _width(min(x.low, y.low), max(x.high, y.high))
            for k, (s, t) in reversed(list(enumerate(zip(x.word(width), y.word(width))))):
                turn = signed and k == width - 1  # the sign bit counts the other way
                s, t = s ^ turn, t ^ turn
                p, q, r, u = b.or_(s, first), b.or_(t, second), b.and_(s, second ^ 1), b.and_(t, first ^ 1)
                low.append(b.and_(p, q) ^ turn)
                high.append(b.or_(r, u) ^ turn)
                ahead = b.and_(p, second ^ 1)
                first, second = b.and_(ahead, u ^ 1), b.and_(ahead ^ 1, q)
            self.exchanged[key] = (self.make(low[::-1], min(x.low, y.low), min(x.high, y.high)),
                                   self.make(high[::-1], max(x.low, y.low), max(x.high, y.high)))
        return self.exchanged[key]

    def equal(self, x, y):
        if x.high < y.low or y.high < x.low:
            return 0
        width = max(len(x.bits), len(y.bits)) + 1
        return self.bit(self.b.equal(x.word(width), y.word(width)))

    def shift(self, x, amount, right):
        if amount.low < 0:
            amount = self.exact(amount)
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
            return self.make(self._stages(x.bits, amount.bits, True, "sign" if x.low < 0 else "zero"), low, high)
        low, high = min(x.low << k, x.low), max(x.high << k, x.high)
        return self.make(self._stages(x.word(_width(low, high)), amount.bits), low, high)

    def _stages(self, word, amount, right=False, fill="zero"):
        """A barrel shifter that starts with the lowest or the highest bit of the amount."""
        for k in sorted(range(len(amount)), reverse=self.style["select"] == "high"):
            word = self.b.shift(word, [0] * k + [amount[k]], right, fill)
        return word

    def choose(self, condition, then, other):
        if isinstance(then, (tuple, list)) and type(then) is type(other) and len(then) == len(other):
            return type(then)(self.choose(condition, t, o) for t, o in zip(then, other))
        if then is other:
            return then
        x, y = self.lift(then), self.lift(other)
        pair = isinstance(condition, Int) and condition.compared
        if pair and x.low < x.high and y.low < y.high:
            for k, (p, q) in enumerate(((x, y), (y, x))):
                if p.bits == pair[0].bits and q.bits == pair[1].bits and self.style["exchange"] == "together":
                    return self._exchange(*pair)[k]
        low, high = min(x.low, y.low), max(x.high, y.high)
        width = _width(low, high)
        return self.make(self.b.mux_word(self.truth(condition), x.word(width), y.word(width)), low, high)

    def truth(self, value):
        return self.b.any_(self.lift(value).bits) if isinstance(value, Int) else int(bool(value))

    def lookup(self, table, index):
        if not isinstance(index, Int):
            return table[index]
        if index.low < 0 or index.high >= len(table):
            index = self.exact(index)
        if index.low == index.high and 0 <= index.low < len(table):
            return table[index.low]
        if index.low < 0 or index.high >= len(table):
            raise Unsupported(f"table index range {index.low}..{index.high} is outside 0..{len(table) - 1}")
        rows = [self.lift(v) for v in table[:index.high + 1]]
        low, high = min(r.low for r in rows), max(r.high for r in rows)
        width = _width(low, high)
        bits, words = index.bits, [r.word(width) for r in rows]
        if self.style["select"] == "high":  # reverse the index to test its highest bit first
            words += [[0] * width] * ((1 << len(bits)) - len(words))
            words = [words[int(f"{i:0{len(bits)}b}"[::-1], 2)] for i in range(len(words))]
            bits = bits[::-1]
        return self.make(self.b.choose(bits, words), low, high)


def _derive(result, x, function):
    """Remember that result = function(x) on plain numbers, unless x has more bits than result."""
    base, inner = x.origin or (x, lambda value: value)
    if isinstance(result, Int) and result is not x and _width(base.low, base.high) <= _width(result.low, result.high):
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
        "floordiv": lambda c, x, y: c.divmod(x, y, False)[0], "mod": Circuit.mod,
        "lshift": lambda c, x, y: c.shift(x, y, False), "rshift": lambda c, x, y: c.shift(x, y, True),
        "and": lambda c, x, y: c.logic(x, y, c.b.and_, "and"),
        "or": lambda c, x, y: c.logic(x, y, c.b.or_, "or"),
        "xor": Circuit.xor,
    }.items():
        forward, reverse = binary(function, getattr(operator, f"__{name}__", None))
        setattr(Int, f"__{name}__", forward)
        setattr(Int, f"__r{name}__", reverse)
    for name, function in {
        "lt": Circuit.less, "gt": lambda c, x, y: c.less(y, x),
        "le": lambda c, x, y: _not(c.less(y, x)), "ge": lambda c, x, y: _not(c.less(x, y)),
        "eq": Circuit.equal, "ne": lambda c, x, y: 1 - c.equal(x, y),
    }.items():
        setattr(Int, f"__{name}__", binary(function)[0])
    Int.__neg__ = lambda self: 0 - self
    Int.__pos__ = lambda self: self
    Int.__invert__ = lambda self: _derive(
        self.c.make([x ^ 1 for x in self.bits] + [1], -self.high - 1, -self.low - 1), self, operator.invert)
    Int.__abs__ = lambda self: self.c.abs(self)


_operators()


def _inside(nodes, *skip):
    """Every node below, but not what is in a function or in a node of the types to skip."""
    for node in nodes:
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.Lambda, *skip)):
            yield from _inside(ast.iter_child_nodes(node), *skip)


def _single_return(body):
    """The statements with every return at the end, or as they are when no if outside of a loop returns. What
    follows an if that returns moves into its branches."""
    copies = 0

    def returns(nodes):
        return any(isinstance(n, ast.Return) for n in _inside(nodes, ast.For, ast.While))

    def last(nodes):
        nonlocal copies
        for i, node in enumerate(nodes):
            if isinstance(node, ast.Return):
                value = node.value or ast.Constant(None)
                return [*nodes[:i], ast.Assign([ast.Name("_result", ast.Store())], value)]
            if isinstance(node, ast.If) and returns([node]):
                copies += 1
                if copies > 200:
                    raise Unsupported("too many ways to a return")
                rest = nodes[i + 1:]
                new = ast.If(node.test, last(node.body + copy.deepcopy(rest)), last(node.orelse + rest))
                new.needed = ["_result"]  # nothing else is read after it
                return [*nodes[:i], ast.copy_location(new, node)]
        return [*nodes, ast.Assign([ast.Name("_result", ast.Store())], ast.Constant(None))]

    if not returns([n for n in body if isinstance(n, ast.If)]):
        return body
    return [*last(body), ast.Return(ast.Name("_result", ast.Load()))]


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
        if len(node.ops) > 1:  # a < b < c is a < b and b < c
            values = [node.left, *node.comparators]
            if any(isinstance(n, (ast.Call, ast.NamedExpr)) for v in values[1:-1] for n in ast.walk(v)):
                raise Unsupported("a call inside a chained comparison would run twice: split it with 'and'")
            return self.visit(ast.BoolOp(ast.And(), [
                ast.Compare(copy.deepcopy(x), [op], [y]) for x, op, y in zip(values, node.ops, values[1:])]))
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node):
        node.body = _single_return(node.body)
        self.generic_visit(node)
        return node

    def visit_Subscript(self, node):
        self.generic_visit(node)
        if isinstance(node.ctx, ast.Load) and not isinstance(node.slice, ast.Slice):
            return self.call("_get", node.value, node.slice)
        return node

    def visit_If(self, node):
        stores = [n for part in node.body + node.orelse for n in ast.walk(part)
                  if isinstance(getattr(n, "ctx", None), ast.Store)]
        written = sorted({n.id for n in stores if isinstance(n, ast.Name)})
        lists = set()  # whose elements are assigned
        for n in stores:
            if isinstance(n, ast.Subscript):
                while isinstance(n, ast.Subscript):
                    n = n.value
                lists.add(n.id if isinstance(n, ast.Name) else None)
        lists = sorted(lists, key=str)
        plain = all(isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.If, ast.For, ast.Pass))
                    for part in node.body + node.orelse for n in ast.walk(part) if isinstance(n, ast.stmt))
        plain = plain and None not in lists and not set(lists) & set(written) and not any(
            isinstance(n, ast.Attribute) for n in stores)
        self.generic_visit(node)
        self.count += 1
        test, old, then, kept = (f"_{word}{self.count}" for word in ("test", "old", "then", "kept"))
        # Unbound names are read through locals() so that a branch may introduce a variable.
        lines = [f"{old} = _read(locals(), {written!r})", "BODY", f"{then} = _read(locals(), {written!r})"]
        lines += [f"{name} = {old}[{name!r}]" for name in written]
        if lists and plain:
            lines = [f"{kept} = _keep([{', '.join(lists)}])", *lines, f"{kept} = _swap({kept})"]
        lines += ["ORELSE"]
        lines += [f"{name} = _merge({test}, {then}[{name!r}], {name})"
                  for name in getattr(node, "needed", written)]
        if lists and plain:
            lines += [f"_join({test}, {kept})"]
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
        raise Unsupported(f"line {line}: an if that depends on the input may only assign local variables or "
                          "elements of lists, or return outside of loops")

    def keep(lists):
        """[(list, its elements now)] of these lists and the lists in them."""
        kept, seen = [], set()

        def visit(value):
            if isinstance(value, list) and id(value) not in seen:
                seen.add(id(value))
                kept.append((value, list(value)))
                for item in value:
                    visit(item)
        for value in lists:
            if not isinstance(value, list):
                raise Unsupported("an if that depends on the input may only assign elements of lists")
            visit(value)
        return kept

    def swap(kept):
        """Undo a branch and return what it left behind."""
        left = [(value, list(value)) for value, _ in kept]
        for value, items in kept:
            value[:] = items
        return left

    def join(condition, left):
        for value, items in left:
            if len(value) != len(items):
                raise Unsupported("the input decides the length of a list")
            value[:] = [t if t is o else circuit.choose(condition, t, o) for t, o in zip(items, value)]

    return dict(
        _if=choose, _and=fold(False), _or=fold(True),
        _not=lambda v: circuit.bit(circuit.truth(v) ^ 1) if isinstance(v, Int) else not v,
        _get=circuit.lookup, _merge=merge, _refuse=refuse, _keep=keep, _swap=swap, _join=join, _symbolic=lambda v: isinstance(v, Int),
        _read=lambda scope, names: {name: scope.get(name, unbound) for name in names},
        isqrt=lambda v: circuit.isqrt(v) if isinstance(v, Int) else math.isqrt(v))


def build(source, case, style):
    """Return the aigtools.Aig of function f in source. A Style notes the choices it used."""
    if set(style) != set(STYLES) or not all(_known(*item) for item in style.items()):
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


def _known(name, choice):
    known = STYLES[name]
    return re.fullmatch(known, str(choice)) if known is DIGITS else choice in known


def styles(config):
    """The listed choices by name, after a check of the whole config."""
    if not isinstance(config, dict):
        raise ValueError("config must be an object")
    for key, module in (("affine", affine), ("symmetry", symmetry), ("flat", flat), ("overlay", overlay)):
        opts = config.get(key)
        if (not isinstance(opts, dict) or opts.keys() != module.SETTINGS
                or any(type(v) is not int or v < 0 for v in opts.values())):
            raise ValueError(f"{key} needs nonnegative integers: {sorted(module.SETTINGS)}")
    if config.get("front") not in ("joint", "kind"):
        raise ValueError("front must be joint or kind")
    if set(config) != {*STYLES, "margin", "front", "partition", "affine", "symmetry", "flat", "overlay"} or type(config["margin"]) not in (int, float) or not config["margin"] >= 0:
        raise ValueError(f"config needs partition, a margin that is not negative and exactly these lists: {', '.join(STYLES)}")
    numbers = config["partition"]
    if set(numbers) != partition.SETTINGS or type(numbers["powers"]) is not list or not all(
            type(v) in ((int, float) if k in ("share", "powers") else (int,)) and v >= 0
            for k, own in numbers.items() for v in (own if k == "powers" else [own])):
        raise ValueError(f"partition needs exactly {', '.join(sorted(partition.SETTINGS))}")
    for name, choices in ((k, config[k]) for k in STYLES):
        if not all(_known(name, choice) for choice in choices):
            raise ValueError(f"{name} must be chosen from {STYLES[name]}: {choices}")
        if not choices or len(set(map(str, choices))) != len(choices):
            raise ValueError(f"{name} needs at least one choice and none twice: {choices}")
    return {k: config[k] for k in STYLES}


def following(style, choices):
    """The next style after a build with this one, or None. Only choices that the build looked up are
    changed, the last one first: what a build looks up next depends on the choices before alone."""
    used = list(style.used.items())
    while used:
        name, value = used.pop()
        rest = choices[name][choices[name].index(value) + 1:]
        if rest:
            style = Style({k: v[0] for k, v in choices.items()} | dict(used) | {name: rest[0]})
            style.used = dict(used) | {name: rest[0]}  # the build will look these up first
            return style
    return None


def spread(items):
    """The first item, the last one, the middle and so on, so that any few are far apart."""
    order, gaps = [0, len(items) - 1], deque([(0, len(items) - 1)])
    while gaps:
        low, high = gaps.popleft()
        if high - low > 1:
            order.append((low + high) // 2)
            gaps += [(low, order[-1]), (order[-1], high)]
    return [items[i] for i in dict.fromkeys(order)] if items else []


def near(records, margin):
    """The graphs with at most margin more ANDs than the best one that is no deeper."""
    return [r for r in records if r["ands"] <= (1 + margin) * min(
        o["ands"] for o in records if o["depth"] <= r["depth"])]


def cofactor_start(rows, inputs, low, budget):
    """Group identical low cofactors and recursively synthesize their enable masks."""
    b = aigwords.Builder(inputs)
    cache = {}
    complement = bytes.maketrans(b"01", b"10")

    class TooLarge(Exception):
        pass

    def synth(row, offset, width):
        if len(b._gates) > budget:
            raise TooLarge
        if b"1" not in row:
            return 0
        if b"0" not in row:
            return 1
        if width == 1:
            return b.words[0][offset] ^ (row[0] & 1)
        # Drop the constant branch and share complemented functions.
        flip = row[0] & 1
        if flip:
            row = row.translate(complement)
        key = offset, row
        if key not in cache:
            split = low if width == inputs else (width + 1) // 2
            stride = 1 << split
            groups = {}
            for i in range(0, len(row), stride):
                child = row[i:i + stride]
                groups.setdefault(child, []).append(i // stride)
            inv = int(b"1" * stride in groups)
            terms = []
            for child, codes in groups.items():
                value = synth(child, offset, split) ^ inv
                if not value:
                    continue
                mask = bytearray(b"0" * (len(row) // stride))
                for code in codes:
                    mask[code] = ord("1")
                enable = synth(bytes(mask), offset + split, width - split)
                term = b.and_(enable, value)
                heapq.heappush(terms, (b.level(term), term))
            while len(terms) > 1:
                term = b.or_(heapq.heappop(terms)[1], heapq.heappop(terms)[1])
                heapq.heappush(terms, (b.level(term), term))
            cache[key] = terms[0][1] ^ inv
        return cache[key] ^ flip

    try:
        for row in rows:
            b.output(synth(row, 0, inputs))
    except TooLarge:
        return None
    return b.aig() if len(b._gates) <= budget else None


def orbit_start(case, truth):
    """Factor a rotation-equivariant table through the least rotation of each input."""
    n = case["inputs"]
    if n != case["outputs"]:
        return None
    rows = [r[::-1] for r in truth_rows(truth, n, n)]
    size = 1 << n

    def rotate(x, k):
        return (x >> k) | ((x << (n - k)) & (size - 1))

    def matches(step):
        pairs = tuple(zip(rows, rows[step:] + rows[:step]))
        for x in range(size):
            rotated = rotate(x, step)
            if any(row[rotated] != shifted[x] for row, shifted in pairs):
                return False
        return True

    for step in range(1, n):
        if n % step == 0 and matches(step):
            break
    else:
        return None

    b = aigwords.Builder(n)
    shifts = range(0, n, step)
    inputs = b.words[0]
    words = [inputs[k:] + inputs[:k] for k in shifts]
    # Ties need no priority logic. Equal rotations also give equal rotated outputs.
    enables = [b.all_(b.less(v, w, arch="tree") ^ 1 for v in words if v != w) for w in words]
    bits = [b.any_(b.and_(e, w[i]) for e, w in zip(enables, words)) for i in range(n)]
    care = bytes(all(x <= rotate(x, k) for k in shifts) for x in range(size))

    class TooLarge(Exception):
        pass

    def grouped(row, start, width):
        if len(b._gates) > aigwords.MAX_ANDS:
            raise TooLarge
        # Skip empty subcubes and merge equivalent children before building each selector.
        if not care.count(1, start, start + width):
            return None
        if width == 1:
            return row[start] - ord("0")
        count = min(width, 4)
        stride = width // count
        index = stride.bit_length() - 1
        groups = {}
        for k in range(count):
            child = grouped(row, start + k * stride, stride)
            if child is not None:
                groups.setdefault(child, []).append(k)
        if len(groups) == 1:
            return next(iter(groups))
        selectors = bits[index:width.bit_length() - 1]
        # Use the complemented sum when a constant-one branch can drop out.
        inv = int(1 in groups)
        terms = []
        for value, codes in groups.items():
            if value == inv:
                continue
            enable = b.any_(b.all_(bit ^ 1 ^ (k >> j & 1) for j, bit in enumerate(selectors))
                            for k in codes)
            terms.append(b.and_(enable, value ^ inv))
        return b.any_(terms) ^ inv

    try:
        result = [grouped(row, 0, size) for row in rows]
    except TooLarge:
        return None
    for i in range(n):
        b.output(b.any_(b.and_(e, result[(i - k) % n]) for e, k in zip(enables, shifts)))
    return b.aig() if len(b._gates) <= aigwords.MAX_ANDS else None


def compile_case(case_dir, truth, config, out):
    """Write each distinct graph once. Return the records with the Pareto front first, in an
    order that gives the first few search workers starts far apart."""
    source = (case_dir / "function.py").read_text()
    case = json.loads((case_dir / "case.json").read_text())
    out.mkdir(parents=True)
    graphs, choices = {}, styles(config)

    def candidates():
        def limit(depth):
            return (1 + config["margin"]) * min(
                (g["ands"] for g in graphs.values() if g["depth"] <= depth), default=math.inf)
        style, promising, both = Style({k: v[0] for k, v in choices.items()}), {}, False
        while style:
            # The timed multipliers are slow. They cannot save a reciprocal that is far too large with the others.
            way = style.used.get("divisor", "digits") != "digits" and style.get("residue")
            if way and style.used.get("multiplier") in HEIGHTS and not promising.get(way, True):
                if both:
                    style.used["residue"] = way  # the other one is still to be tried
            else:
                graph = build(source, case, style)
                yield graph, style.used
                way = style.used.get("divisor", "digits") != "digits" and style.get("residue")
                both = both or "residue" in style.used
                if way:
                    promising[way] = promising.get(way, False) or graph.ands <= FAR * limit(graph.depth)
            style = following(style, choices)
        if graphs and min(g["depth"] for g in graphs.values()) > case.get("depth", math.inf):
            graph = orbit_start(case, truth)
            if graph is not None and graph.depth <= case["depth"]:
                yield graph, {"truth": "orbit"}

        if graphs and case["inputs"] >= 2:
            n = case["inputs"]
            rows = [r[::-1] for r in truth_rows(truth, n, case["outputs"])]
            budget = min(aigwords.MAX_ANDS, 8 * min(g["ands"] for g in graphs.values()))
            for low in range(max(1, n // 2 - 2), min(n, n // 2 + 4)):
                graph = cofactor_start(rows, n, low, budget)
                if graph is not None:
                    yield graph, {"truth": "cofactor", "low": low}
            values = [sum((row[x] - ord("0")) << i for i, row in enumerate(rows)) for x in range(1 << n)]

            def plane(style):
                def build(b, wires, least, value, size):
                    circuit = Circuit(n, style)
                    circuit.b = b
                    return circuit._plane(wires, value, size, (), least)
                return build
            planes = {
                (("plane", sums), ("outer", outer)): plane({"plane": sums, "outer": outer})
                for sums in (*choices["plane"], "thresholds") for outer in choices["outer"]}
            outputs = case["outputs"]
            yield from partition.starts(values, n, outputs, config["partition"], lambda: Builder(n), planes,
                                        min(aigwords.MAX_ANDS, config["partition"]["size"] * min(
                                            g["ands"] for g in graphs.values())))
            yield from affine.starts(values, n, outputs, config["affine"], lambda: aigwords.Builder(n),
                                     limit, aigwords.MAX_ANDS)
            if "shared" in choices["plane"]:
                for outer in choices["outer"]:
                    planes[(("plane", "blocks"), ("outer", outer))] = plane({"plane": "blocks", "outer": outer})
            yield from symmetry.starts(values, n, outputs, config["symmetry"], lambda: aigwords.Builder(n),
                                       planes, aigwords.MAX_ANDS)

            def early():
                b = Builder(n)
                b.early = True
                return b
            for b, style in flat.starts(values, n, outputs, config["flat"], early):
                if partition._gates(b, b.outputs) <= aigwords.MAX_ANDS:
                    yield b.aig(), style
            if config["overlay"]["passes"]:
                laid = []
                for record in near(list(graphs.values()), config["margin"]):
                    names, results, gates = _parse((out / record["file"]).read_bytes())
                    laid.append((_order(names, results, gates)[0], gates, results))
                for b, depth in overlay.starts(laid, n, config["overlay"], lambda: Builder(n)):
                    yield b.aig(), {"truth": "overlay", "level": depth}

    for graph, style in candidates():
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
    triggers = {}  # {name: the choices that built a graph}, also of graphs that are dropped below
    for name, choice in {(k, str(v)) for g in graphs.values() for s in g["styles"] for k, v in s.items()
                         if k in STYLES or k == "truth"}:
        triggers.setdefault(name, []).append(choice)
    (out / "triggers.json").write_text(json.dumps({k: sorted(v) for k, v in sorted(triggers.items())}) + "\n")
    kinds = {}  # a start that search improves a lot can be larger and deeper than one of another kind
    for record in graphs.values():
        kind = record["styles"][0].get("truth", "written") if config["front"] == "kind" else ""
        kinds.setdefault(kind, []).append(record)
    records = [r for kind in kinds.values() for r in near(kind, config["margin"])]
    for record in graphs.values():
        if record not in records:
            (out / record["file"]).unlink()
    records.sort(key=lambda r: (r["ands"], r["depth"], r["sha256"]))
    for kind in kinds.values():
        shallowest = math.inf
        for record in records:
            if record in kind:
                record["pareto"] = record["depth"] < shallowest
                shallowest = min(shallowest, record["depth"])
    records = spread([r for r in records if r["pareto"]]) + [r for r in records if not r["pareto"]]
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
