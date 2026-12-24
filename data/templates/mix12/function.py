def f(x: int) -> int:
    """Nine rounds of a nonlinear feedback on a cyclic 12-bit state, with the input as key."""
    state = x
    for step in range(9):
        turned = state >> 1 | (state & 1) << 11
        other = state >> 5 | (state & 31) << 7
        state = state ^ (turned & other) ^ (x >> (step % 3) & 0x249)
    return state
