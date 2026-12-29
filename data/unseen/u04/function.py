"""Sum of two 7-bit floating-point numbers, rounded once. All codes are finite."""


def units(code: int) -> int:
    """A sign bit, 2 exponent bits and 4 fraction bits, with subnormals, in units of its smallest subnormal."""
    exponent, fraction = code >> 4 & 3, code & 15
    size = ((16 + fraction) << exponent) >> 1 if exponent else fraction
    return -size if code >> 6 else size


def pack(total: int, negative_zero: int) -> int:
    """Round total, in units of the smallest positive result, to 2 exponent and 4 fraction bits, to nearest, ties to even.
    There are subnormals but no infinity: larger values become the largest one."""
    size = abs(total)
    drop = 0  # low bits to round away; a subnormal result keeps the first value
    for k in range(1, 3):
        drop = k if size >= 16 << k else drop
    twice = (size << 1) >> drop  # one more bit than is kept
    lost = (size << 1) - (twice << drop)
    up = twice & 1 and (twice & 2 or lost > 0)
    # A carry out of the fraction moves to the next exponent.
    code = ((drop) << 4) + (twice >> 1) + (1 if up else 0)
    code = code if code < 63 else 63
    return code | (64 if total < 0 or (total == 0 and negative_zero) else 0)


def f(x: int) -> int:
    a, b = x & 127, x >> 7
    return pack(units(a) + units(b), a >> 6 & b >> 6)
