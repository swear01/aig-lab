def f(x: int) -> int:
    """Product of an unsigned 9-bit and an unsigned 7-bit field."""
    return (x & 511) * (x >> 9)
