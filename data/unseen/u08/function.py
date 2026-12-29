"""Decoder of a shortened binary BCH code of length 14 that corrects up to 2 wrong bits.

Bit i of the word belongs to the power a^i in GF(16) with a^4 = a + 1. If a code word differs in at most 2 bits from
the input, the result is that code word, otherwise the input itself."""
from itertools import combinations

CHECK = [17, 130, 196, 168, 243, 22, 140, 203, 165, 250, 23, 142, 207, 173]  # the syndrome of an error in bit i
ERROR = [0] * 256
for count in range(1, 2 + 1):
    for places in combinations(range(14), count):
        syndrome = 0
        for i in places:
            syndrome ^= CHECK[i]
        ERROR[syndrome] = sum(1 << i for i in places)


def f(x: int) -> int:
    syndrome = 0
    for i in range(14):
        syndrome ^= (x >> i & 1) * CHECK[i]
    return x ^ ERROR[syndrome]
