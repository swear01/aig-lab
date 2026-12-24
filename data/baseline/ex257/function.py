def f(x: int) -> int:
    """Full product of two unsigned 6-bit fields."""
    return (x & 63) * (x >> 6)
