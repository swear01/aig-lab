"""Product of two bytes in GF(2^8) modulo x^8 + x^4 + x^3 + x + 1."""


def f(x: int) -> int:
    a, b = x & 255, x >> 8
    product = 0
    for i in range(8):
        product ^= (b >> i & 1) * (a << i)
    for i in range(14, 7, -1):
        product ^= (product >> i & 1) * (0x11b << (i - 8))
    return product
