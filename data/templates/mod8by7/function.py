def f(x: int) -> int:
    """Remainder of an 8-bit by a 7-bit field, the dividend for a zero divisor."""
    a, b = x & 255, x >> 8
    return a % b if b else a
