def f(x: int) -> int:
    """Quotient and remainder of a 9-bit by a 5-bit field, all ones for a zero divisor."""
    a, b = x & 511, x >> 9
    return (a // b) | (a % b) << 9 if b else 0x3FFF
