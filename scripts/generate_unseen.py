#!/usr/bin/env python3
"""Write the 16 cases of issue #145 again: python3 scripts/generate_unseen.py OUT

The definitions, the allowed parameters and the draw are those sealed before the seed existed. The rules and the
publication date are in docs/families.md."""
import json, random, sys
from pathlib import Path

FLOAT = '''"""{title} on {n}-bit floating-point words: a sign bit, {E} exponent bits with bias {B}, {M} fraction bits.

The exponent field of all ones holds infinity (fraction 0) and NaN, as in IEEE 754. Subnormal inputs count as
signed zeros, subnormal results become zeros with the sign of the result, NaN results have only the top fraction
bit set and no sign, and rounding is to nearest, ties to even."""
import math

TOP = (1 << {E}) - 1
INF = TOP << {M}
NAN = INF | 1 << {M} - 1


def decode(code):
    exponent, fraction = code >> {M} & TOP, code & (1 << {M}) - 1
    size = 0.0 if exponent == 0 else math.ldexp((1 << {M}) + fraction, exponent - {B} - {M})
    size = size if exponent < TOP else math.nan if fraction else math.inf
    return -size if code >> {sign} else size


def encode(value):
    if value != value:
        return NAN
    sign = (math.copysign(1.0, value) < 0) << {sign}
    if value == 0 or math.isinf(value):
        return sign | (INF if value else 0)
    mantissa, power = math.frexp(abs(value))
    scaled = round(math.ldexp(mantissa, {M} + 1))  # to even; may carry into the exponent
    code = (power - 1 + {B} << {M}) + scaled - (1 << {M})
    return sign | (0 if code < 1 << {M} else min(code, INF))


def function(value):
{body}


TABLE = [encode(function(decode(code))) for code in range(1 << {n})]


def f(x: int) -> int:
    return TABLE[x]
'''
EXP = '''    if value != value or math.isinf(value):
        return value if value != value or value > 0 else 0.0
    return math.inf if value > 2000 else 0.0 if value < -2000 else {}
'''
EXP = EXP.rstrip("\n")
def power(call):  # Python raises on overflow; every finite input is far inside after this clip
    return EXP.format(call)
LOG = '''    if value != value or value < 0:
        return math.nan
    return -math.inf if value == 0 else value if math.isinf(value) else {}'''
TRIG = "    return math.nan if math.isinf(value) else {}"
UNARY = {
    "exp": ("Natural exponential", power("math.exp(min(max(value, -700.0), 700.0))")),
    "exp2": ("Base-2 exponential", power("2.0 ** min(max(value, -1000.0), 1000.0)")),
    "exp10": ("Base-10 exponential", power("10.0 ** min(max(value, -300.0), 300.0)")),
    "ln": ("Natural logarithm", LOG.format("math.log(value)")),
    "log2": ("Base-2 logarithm", LOG.format("math.log2(value)")),
    "log10": ("Base-10 logarithm", LOG.format("math.log10(value)")),
    "sin": ("Sine in radians", TRIG.format("math.sin(value)")),
    "tan": ("Tangent in radians", TRIG.format("math.tan(value)")),
    "sinh": ("Hyperbolic sine", "    return value if math.isinf(value) else math.sinh(min(max(value, -700.0), 700.0))"),
    "tanh": ("Hyperbolic tangent", "    return math.tanh(value)"),
    "sigmoid": ("Logistic sigmoid", "    return value if value != value else 1 / (1 + math.exp(-min(max(value, -700.0), 700.0)))"),
}

ROUND = '''
def pack(total: int, negative_zero: int) -> int:
    """Round total{unit} to {E} exponent and {M} fraction bits, to nearest, ties to even.
    There are subnormals but no infinity: larger values become the largest one."""
    size = abs(total)
    drop = {drop}  # low bits to round away; a subnormal result keeps the first value
    for k in range({first}, {last}):
        drop = k if size >= {hidden} << k else drop
    twice = (size << 1) >> drop  # one more bit than is kept
    lost = (size << 1) - (twice << drop)
    up = twice & 1 and (twice & 2 or lost > 0)
    # A carry out of the fraction moves to the next exponent.
    code = ((drop{minus}) << {M}) + (twice >> 1) + (1 if up else 0)
    code = code if code < {largest} else {largest}
    return code | ({sign} if total < 0 or (total == 0 and negative_zero) else 0)
'''
UNITS = '''
def {name}(code: int) -> int:
    """A sign bit, {E} exponent bits and {M} fraction bits, with subnormals, in units of its smallest subnormal."""
    exponent, fraction = code >> {M} & {emask}, code & {fmask}
    size = (({hidden} + fraction) << exponent) >> 1 if exponent else fraction
    return -size if code >> {sign} else size
'''


def units(name, E, M):
    return UNITS.format(name=name, E=E, M=M, sign=E + M, emask=(1 << E) - 1, fmask=(1 << M) - 1, hidden=1 << M)


def packer(E, M, finer):
    """finer: the total counts units of 2^-finer output subnormals."""
    return ROUND.format(E=E, M=M, drop=finer, first=finer + 1, last=finer + (1 << E) - 1, hidden=1 << M,
                        minus=f" - {finer}" if finer else "", sign=1 << E + M, largest=(1 << E + M) - 1,
                        unit=f", in units of 1/{1 << finer} of the smallest positive result," if finer else
                             ", in units of the smallest positive result,")


def add(E, M):
    w = 1 + E + M
    return 2 * w, w, f'''"""Sum of two {w}-bit floating-point numbers, rounded once. All codes are finite."""

{units("units", E, M)}
{packer(E, M, 0)}

def f(x: int) -> int:
    a, b = x & {(1 << w) - 1}, x >> {w}
    return pack(units(a) + units(b), a >> {w - 1} & b >> {w - 1})
'''


def dot(e, m, E, M, finer):
    w = 1 + e + m
    return 4 * w, 1 + E + M, f'''"""a*c + b*d of four {w}-bit floating-point numbers, summed exactly and rounded once to {1 + E + M} bits."""

{units("units", e, m)}
{packer(E, M, finer)}

def f(x: int) -> int:
    a, b, c, d = x & {(1 << w) - 1}, x >> {w} & {(1 << w) - 1}, x >> {2 * w} & {(1 << w) - 1}, x >> {3 * w}
    return pack(units(a) * units(c) + units(b) * units(d), (a ^ c) >> {w - 1} & (b ^ d) >> {w - 1})
'''


def products(terms, bits, E, M, finer):
    n, mask = 2 * terms * bits, (1 << bits) - 1
    return n, E + M, f'''"""Sum of {terms} products of unsigned {bits}-bit numbers, rounded once to {E} exponent and {M} fraction bits."""

{packer(E, M, finer)}

def f(x: int) -> int:
    total = 0
    for k in range({terms}):
        total += (x >> {2 * bits} * k & {mask}) * (x >> {2 * bits} * k + {bits} & {mask})
    return pack(total, 0) & {(1 << E + M) - 1}
'''


def fma(e, m, E, M, up):
    w, v = 1 + e + m, 1 + E + M
    return 2 * w + v, v, f'''"""a*b + c, rounded once: a and b are {w}-bit and c is a {v}-bit floating-point number, as is the result."""

{units("small", e, m)}
{units("units", E, M)}
{packer(E, M, up)}

def f(x: int) -> int:
    a, b, c = x & {(1 << w) - 1}, x >> {w} & {(1 << w) - 1}, x >> {2 * w}
    return pack(small(a) * small(b) + (units(c) << {up}), (a ^ b) >> {w - 1} & c >> {v - 1})
'''


def powers(poly, m):
    out, v = [], 1
    for _ in range((1 << m) - 1):
        out.append(v)
        v = v << 1 ^ (poly if v >> m - 1 else 0)
    return out


def bch(poly, t, n):
    a = powers(poly, 4)
    rows = []
    for i in range(n):
        s, shift = 0, 0
        for r in range(t):  # alpha^(5i) only takes three values, so the last part needs two bits
            p = a[(2 * r + 1) * i % 15]
            if r == 2:
                p = {a[0]: 1, a[5]: 2, a[10]: 3}[p]
                s |= p << shift; shift += 2
            else:
                s |= p << shift; shift += 4
        rows.append(s)
    return rows, t, 4 * min(t, 2) + 2 * (t > 2)


CODE = '''"""Decoder of a shortened binary BCH code of length {n} that corrects up to {t} wrong bits.

Bit i of the word belongs to the power a^i in GF(16) with a^4 = {tail}. If a code word differs in at most {t} bits from
the input, the result is that code word, otherwise the input itself."""
from itertools import combinations

CHECK = {rows}  # the syndrome of an error in bit i
ERROR = [0] * {size}
for count in range(1, {t} + 1):
    for places in combinations(range({n}), count):
        syndrome = 0
        for i in places:
            syndrome ^= CHECK[i]
        ERROR[syndrome] = sum(1 << i for i in places)


def f(x: int) -> int:
    syndrome = 0
    for i in range({n}):
        syndrome ^= (x >> i & 1) * CHECK[i]
    return x ^ ERROR[syndrome]
'''


def bch_case(poly, t, n):
    rows, t, width = bch(poly, t, n)
    return n, n, CODE.format(n=n, t=t, rows=rows, size=1 << width, tail={0b10011: "a + 1", 0b11001: "a^3 + 1"}[poly])


RS = '''"""Decoder of a shortened Reed-Solomon code: {length} symbols of {m} bits, two of them redundant, over GF({q}) with {rel}.

The symbols c[0..{last}], lowest bits first, form a code word when c(a^{b}) = c(a^{b1}) = 0. If a code word differs from the
input in at most one symbol, the result is that code word, otherwise the input itself."""

CHECK = {rows}  # the syndrome of an error in bit i
ERROR = [0] * {size}
for place in range({length}):
    for value in range(1, {q}):
        syndrome = 0
        for i in range({m}):
            syndrome ^= (value >> i & 1) * CHECK[{m} * place + i]
        ERROR[syndrome] = value << {m} * place


def f(x: int) -> int:
    syndrome = 0
    for i in range({n}):
        syndrome ^= (x >> i & 1) * CHECK[i]
    return x ^ ERROR[syndrome]
'''
RELATION = {0b1011: "a^3 = a + 1", 0b1101: "a^3 = a^2 + 1", 0b10011: "a^4 = a + 1", 0b11001: "a^4 = a^3 + 1"}


def rs_case(poly, m, length, b):
    a, q = powers(poly, m), 1 << m
    rows = [a[(i + b * place) % (q - 1)] | a[(i + (b + 1) * place) % (q - 1)] << m
            for place in range(length) for i in range(m)]
    n = m * length
    return n, n, RS.format(length=length, m=m, q=q, rel=RELATION[poly], last=length - 1, b=b, b1=b + 1, rows=rows,
                           size=q * q, n=n)


def unary(name, n, E):
    title, body = UNARY[name]
    M = n - 1 - E
    return n, n, FLOAT.format(title=title, n=n, E=E, M=M, B=(1 << E - 1) - 1, sign=n - 1, body=body)


# family -> (maker, every allowed choice of parameters)
ARITHMETIC = {
    "add": (add, [(3, 3), (4, 2), (3, 4), (2, 5), (2, 4)]),
    "dot": (dot, [(e, m, E, M, k) for e, m in ((1, 1), (1, 2), (2, 1)) for E, M in ((3, 3), (3, 2), (4, 2)) for k in (0, 1)]),
    "products": (products, [(t, b, E, M, k) for t, b in ((2, 3), (2, 4), (3, 2), (4, 2)) for E, M in ((3, 3), (3, 4), (3, 2)) for k in (0, 1)]),
    "fma": (fma, [(e, m, E, M, k) for e, m in ((1, 1), (1, 2), (2, 1)) for E, M in ((3, 3), (4, 2), (3, 4)) for k in (0, 1, 2)]),
}
CODES = {
    "bch2": (bch_case, [(p, 2, n) for p in (0b10011, 0b11001) for n in (13, 14, 15)]),
    "bch3": (bch_case, [(p, 3, n) for p in (0b10011, 0b11001) for n in (13, 14, 15)]),
    "rs8": (rs_case, [(p, 3, 5, b) for p in (0b1011, 0b1101) for b in (0, 1, 2)]),
    "rs16": (rs_case, [(p, 4, 4, b) for p in (0b10011, 0b11001) for b in (0, 1, 2)]),
}
FORMATS = [(n, E) for n in (10, 11, 12) for E in (4, 5)]


def order(seed):
    """[(category, family, [parameter choices in the order to try])], 16 slots; reserve functions follow the eight drawn."""
    rng = random.Random(seed)
    names = rng.sample(sorted(UNARY), len(UNARY))
    slots = [("elementary", name, unary, [(name, *p) for p in rng.sample(FORMATS, len(FORMATS))]) for name in names[:8]]
    for category, table in (("arithmetic", ARITHMETIC), ("codes", CODES)):
        for name, (maker, choices) in table.items():
            slots.append((category, name, maker, rng.sample(choices, len(choices))))
    labels = rng.sample(range(1, 17), 16)  # neutral names say nothing about the family
    return [(f"u{label:02d}", *slot) for label, slot in zip(labels, slots)]


def write(folder, made):
    n, outputs, text = made
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "function.py").write_text(text)
    (folder / "case.json").write_text(json.dumps({"inputs": n, "outputs": outputs, "depth": 64}) + "\n")


# Randomness of drand round 6761657, published after the rules were sealed.
SEED = "33c41caca72e9c855953f812e0729bbd9aff3dafd6417b12ddbc053418b89535"
SKIPPED = {"u04": 1}  # the first choice had no starting circuit within depth 64


def main(out):
    for label, _, _, maker, choices in order(SEED):
        write(Path(out) / label, maker(*choices[SKIPPED.get(label, 0)]))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
