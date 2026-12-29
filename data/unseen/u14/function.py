"""a*b + c, rounded once: a and b are 4-bit and c is a 7-bit floating-point number, as is the result."""


def small(code: int) -> int:
    """A sign bit, 1 exponent bits and 2 fraction bits, with subnormals, in units of its smallest subnormal."""
    exponent, fraction = code >> 2 & 1, code & 3
    size = ((4 + fraction) << exponent) >> 1 if exponent else fraction
    return -size if code >> 3 else size


def units(code: int) -> int:
    """A sign bit, 3 exponent bits and 3 fraction bits, with subnormals, in units of its smallest subnormal."""
    exponent, fraction = code >> 3 & 7, code & 7
    size = ((8 + fraction) << exponent) >> 1 if exponent else fraction
    return -size if code >> 6 else size


def pack(total: int, negative_zero: int) -> int:
    """Round total, in units of 1/2 of the smallest positive result, to 3 exponent and 3 fraction bits, to nearest, ties to even.
    There are subnormals but no infinity: larger values become the largest one."""
    size = abs(total)
    drop = 1  # low bits to round away; a subnormal result keeps the first value
    for k in range(2, 8):
        drop = k if size >= 8 << k else drop
    twice = (size << 1) >> drop  # one more bit than is kept
    lost = (size << 1) - (twice << drop)
    up = twice & 1 and (twice & 2 or lost > 0)
    # A carry out of the fraction moves to the next exponent.
    code = ((drop - 1) << 3) + (twice >> 1) + (1 if up else 0)
    code = code if code < 63 else 63
    return code | (64 if total < 0 or (total == 0 and negative_zero) else 0)


def f(x: int) -> int:
    a, b, c = x & 15, x >> 4 & 15, x >> 8
    return pack(small(a) * small(b) + (units(c) << 1), (a ^ b) >> 3 & c >> 6)
