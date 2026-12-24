def f(x: int) -> int:
    """Full product of two signed 6-bit fields."""
    a = (x & 31) - (x & 32)
    b = ((x >> 6) & 31) - ((x >> 6) & 32)
    return (a * b) & 4095
