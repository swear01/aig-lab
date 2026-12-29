"""Hyperbolic tangent on 11-bit floating-point words: a sign bit, 5 exponent bits with bias 15, 5 fraction bits.

The exponent field of all ones holds infinity (fraction 0) and NaN, as in IEEE 754. Subnormal inputs count as
signed zeros, subnormal results become zeros with the sign of the result, NaN results have only the top fraction
bit set and no sign, and rounding is to nearest, ties to even."""
import math

TOP = (1 << 5) - 1
INF = TOP << 5
NAN = INF | 1 << 5 - 1


def decode(code):
    exponent, fraction = code >> 5 & TOP, code & (1 << 5) - 1
    size = 0.0 if exponent == 0 else math.ldexp((1 << 5) + fraction, exponent - 15 - 5)
    size = size if exponent < TOP else math.nan if fraction else math.inf
    return -size if code >> 10 else size


def encode(value):
    if value != value:
        return NAN
    sign = (math.copysign(1.0, value) < 0) << 10
    if value == 0 or math.isinf(value):
        return sign | (INF if value else 0)
    mantissa, power = math.frexp(abs(value))
    scaled = round(math.ldexp(mantissa, 5 + 1))  # to even; may carry into the exponent
    code = (power - 1 + 15 << 5) + scaled - (1 << 5)
    return sign | (0 if code < 1 << 5 else min(code, INF))


def function(value):
    return math.tanh(value)


TABLE = [encode(function(decode(code))) for code in range(1 << 11)]


def f(x: int) -> int:
    return TABLE[x]
