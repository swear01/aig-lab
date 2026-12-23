"""Full-width product of two signed bytes packed into x."""


def f(x: int) -> int:
    a = (x & 0x7f) - (x & 0x80)
    b = ((x >> 8) & 0x7f) - ((x >> 8) & 0x80)
    return (a * b) & 0xffff
