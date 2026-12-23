def f(x: int) -> int:
    """Multiply the two unsigned bytes of a 16-bit input."""
    return (x & 0xff) * ((x >> 8) & 0xff)
