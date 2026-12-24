"""Product of two 7-bit numbers modulo 113."""


def f(x: int) -> int:
    return (x & 127) * (x >> 7) % 113
