def f(x: int) -> int:
    """Product of an unsigned 10-bit and an unsigned 6-bit field."""
    return (x & 1023) * (x >> 10)
