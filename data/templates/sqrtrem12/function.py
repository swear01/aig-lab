from math import isqrt


def f(x: int) -> int:
    """Integer square root of a 12-bit input and what is left over."""
    r = isqrt(x)
    return r | (x - r * r) << 6
