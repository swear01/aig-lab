"""Decoder of a shortened Reed-Solomon code: 4 symbols of 4 bits, two of them redundant, over GF(16) with a^4 = a + 1.

The symbols c[0..3], lowest bits first, form a code word when c(a^0) = c(a^1) = 0. If a code word differs from the
input in at most one symbol, the result is that code word, otherwise the input itself."""

CHECK = [17, 34, 68, 136, 33, 66, 132, 56, 65, 130, 52, 104, 129, 50, 100, 200]  # the syndrome of an error in bit i
ERROR = [0] * 256
for place in range(4):
    for value in range(1, 16):
        syndrome = 0
        for i in range(4):
            syndrome ^= (value >> i & 1) * CHECK[4 * place + i]
        ERROR[syndrome] = value << 4 * place


def f(x: int) -> int:
    syndrome = 0
    for i in range(16):
        syndrome ^= (x >> i & 1) * CHECK[i]
    return x ^ ERROR[syndrome]
