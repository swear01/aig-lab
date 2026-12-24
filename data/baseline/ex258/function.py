def f(x: int) -> int:
    """Full product of two unsigned 7-bit fields."""
    return (x & 127) * (x >> 7)
