def f(x: int) -> int:
    """Unsigned 8-bit quotient, with all bits set on division by zero."""
    dividend = x & 0xFF
    divisor = (x >> 8) & 0xFF
    return dividend // divisor if divisor else 0xFF
