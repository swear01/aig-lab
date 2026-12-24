def f(x: int) -> int:
    """Unsigned 7-bit quotient, with all bits set on division by zero."""
    dividend, divisor = x & 127, x >> 7
    return dividend // divisor if divisor else 127
