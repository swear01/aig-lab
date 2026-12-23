"""Sixteen rounds on a cyclic array of eight two-bit cells."""


def f(x: int) -> int:
    even = 0x5555
    key = x & even
    state = x
    for _ in range(16):
        # Update every bit from the same previous state, wrapping at bit 15.
        ring = state | ((state & 3) << 16)
        mixed = state ^ ((ring >> 1) & (ring >> 2) & 0xffff)
        a = mixed & even
        b = (mixed >> 1) & even
        next_a = (a >> 2) | ((a & 1) << 14)
        flip = (a ^ b) & (a ^ key ^ next_a)
        state = mixed ^ (flip * 3)
    return state
