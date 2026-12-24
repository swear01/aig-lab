"""Two rounds of a 16-bit add, rotate and xor mix with data-dependent selection."""


def f(x: int) -> int:
    a, b = x & 255, x >> 8
    for shift in (3, 6):
        a = (a + b) & 255
        b = ((b << shift | b >> 8 - shift) & 255) ^ a
        a = a ^ (b & 0x5a) if a & 1 else a
    return a | b << 8
