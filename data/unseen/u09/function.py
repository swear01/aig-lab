"""Decoder of a shortened binary BCH code of length 14 that corrects up to 3 wrong bits.

Bit i of the word belongs to the power a^i in GF(16) with a^4 = a + 1. If a code word differs in at most 3 bits from
the input, the result is that code word, otherwise the input itself."""
from itertools import combinations

CHECK = [273, 642, 964, 424, 755, 790, 396, 715, 933, 506, 535, 910, 463, 685]  # the syndrome of an error in bit i
ERROR = [0] * 1024
for count in range(1, 3 + 1):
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
