def f(x: int) -> int:
    """Quotient of an 11-bit by a 5-bit field, all ones for a zero divisor."""
    a, b = x & 2047, x >> 11
    return a // b if b else 2047
