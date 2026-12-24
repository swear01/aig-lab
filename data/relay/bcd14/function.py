"""Five decimal digits of a 14-bit number, four bits each."""


def f(x: int) -> int:
    digits = 0
    for i, power in enumerate((1, 10, 100, 1000, 10000)):
        digits |= x // power % 10 << 4 * i
    return digits
