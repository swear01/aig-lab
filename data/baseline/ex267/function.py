def f(x: int) -> int:
    """Unsigned 6-bit quotient, with all bits set on division by zero."""
    dividend, divisor = x & 63, x >> 6
    return dividend // divisor if divisor else 63
