"""Fourteen rounds on a cyclic array of seven two-bit cells."""


def f(x: int) -> int:
    even = 0x1555
    key = x & even
    state = x
    for _ in range(14):
        # Update every bit from the same previous state, wrapping at bit 13.
        ring = state | ((state & 3) << 14)
        mixed = state ^ ((ring >> 1) & (ring >> 2) & 0x3fff)
        a = mixed & even
        b = (mixed >> 1) & even
        next_a = (a >> 2) | ((a & 1) << 12)
        flip = (a ^ b) & (a ^ key ^ next_a)
        state = mixed ^ (flip * 3)
    return state
