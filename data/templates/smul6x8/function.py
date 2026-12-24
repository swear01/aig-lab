def f(x: int) -> int:
    """Product of a signed 6-bit and a signed 8-bit field."""
    a = (x & 31) - (x & 32)
    b = (x >> 6 & 127) - (x >> 6 & 128)
    return a * b & 0x3FFF
