"""Logistic sigmoid on 12-bit floating-point words: a sign bit, 4 exponent bits with bias 7, 7 fraction bits.

The exponent field of all ones holds infinity (fraction 0) and NaN, as in IEEE 754. Subnormal inputs count as
signed zeros, subnormal results become zeros with the sign of the result, NaN results have only the top fraction
bit set and no sign, and rounding is to nearest, ties to even."""
import math

TOP = (1 << 4) - 1
INF = TOP << 7
NAN = INF | 1 << 7 - 1


def decode(code):
    exponent, fraction = code >> 7 & TOP, code & (1 << 7) - 1
    size = 0.0 if exponent == 0 else math.ldexp((1 << 7) + fraction, exponent - 7 - 7)
    size = size if exponent < TOP else math.nan if fraction else math.inf
    return -size if code >> 11 else size


def encode(value):
    if value != value:
        return NAN
    sign = (math.copysign(1.0, value) < 0) << 11
    if value == 0 or math.isinf(value):
        return sign | (INF if value else 0)
    mantissa, power = math.frexp(abs(value))
    scaled = round(math.ldexp(mantissa, 7 + 1))  # to even; may carry into the exponent
    code = (power - 1 + 7 << 7) + scaled - (1 << 7)
    return sign | (0 if code < 1 << 7 else min(code, INF))


def function(value):
    return value if value != value else 1 / (1 + math.exp(-min(max(value, -700.0), 700.0)))


TABLE = [encode(function(decode(code))) for code in range(1 << 12)]


def f(x: int) -> int:
    return TABLE[x]
