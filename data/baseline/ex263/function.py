def f(x: int) -> int:
    """Full product of two signed 7-bit fields."""
    a = (x & 63) - (x & 64)
    b = ((x >> 7) & 63) - ((x >> 7) & 64)
    return (a * b) & 16383
