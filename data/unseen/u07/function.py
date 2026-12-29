"""Decoder of a shortened Reed-Solomon code: 5 symbols of 3 bits, two of them redundant, over GF(8) with a^3 = a + 1.

The symbols c[0..4], lowest bits first, form a code word when c(a^1) = c(a^2) = 0. If a code word differs from the
input in at most one symbol, the result is that code word, otherwise the input itself."""

CHECK = [9, 18, 36, 34, 28, 51, 52, 59, 46, 43, 14, 23, 22, 39, 29]  # the syndrome of an error in bit i
ERROR = [0] * 64
for place in range(5):
    for value in range(1, 8):
        syndrome = 0
        for i in range(3):
            syndrome ^= (value >> i & 1) * CHECK[3 * place + i]
        ERROR[syndrome] = value << 3 * place


def f(x: int) -> int:
    syndrome = 0
    for i in range(15):
        syndrome ^= (x >> i & 1) * CHECK[i]
    return x ^ ERROR[syndrome]
