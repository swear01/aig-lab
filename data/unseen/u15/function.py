"""Sum of 2 products of unsigned 3-bit numbers, rounded once to 3 exponent and 4 fraction bits."""


def pack(total: int, negative_zero: int) -> int:
    """Round total, in units of the smallest positive result, to 3 exponent and 4 fraction bits, to nearest, ties to even.
    There are subnormals but no infinity: larger values become the largest one."""
    size = abs(total)
    drop = 0  # low bits to round away; a subnormal result keeps the first value
    for k in range(1, 7):
        drop = k if size >= 16 << k else drop
    twice = (size << 1) >> drop  # one more bit than is kept
    lost = (size << 1) - (twice << drop)
    up = twice & 1 and (twice & 2 or lost > 0)
    # A carry out of the fraction moves to the next exponent.
    code = ((drop) << 4) + (twice >> 1) + (1 if up else 0)
    code = code if code < 127 else 127
    return code | (128 if total < 0 or (total == 0 and negative_zero) else 0)


def f(x: int) -> int:
    total = 0
    for k in range(2):
        total += (x >> 6 * k & 7) * (x >> 6 * k + 3 & 7)
    return pack(total, 0) & 127
