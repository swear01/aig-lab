"""Four data-controlled butterfly stages and an XOR of the wire indices."""


def f(x: int) -> int:
    index_mask = 0xf ^ (x & 0xf) ^ (x >> 12)
    word = x
    for stride in (1, 2, 4, 8):
        # All controls and data in this stage come from the same snapshot.
        before = word
        for i in range(16):
            if i & stride:
                continue
            j = i + stride
            if (before >> (i ^ 1)) & 1:
                if ((before >> i) ^ (before >> j)) & 1:
                    word ^= (1 << i) | (1 << j)

    return sum(((word >> i) & 1) << (i ^ index_mask) for i in range(16))
