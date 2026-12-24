"""Twelve rounds on a cyclic array of six two-bit cells."""


def f(x: int) -> int:
    even = 0x555
    key = x & even
    state = x
    for _ in range(12):
        # Update every bit from the same previous state, wrapping at bit 11.
        ring = state | ((state & 3) << 12)
        mixed = state ^ ((ring >> 1) & (ring >> 2) & 0xfff)
        a = mixed & even
        b = (mixed >> 1) & even
        next_a = (a >> 2) | ((a & 1) << 10)
        flip = (a ^ b) & (a ^ key ^ next_a)
        state = mixed ^ (flip * 3)
    return state
