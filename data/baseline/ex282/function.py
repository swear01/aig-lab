"""A 14-bit, two-stage transform controlled by inclusive prefix parity."""


def f(x: int) -> int:
    # First choose between a right rotation by one and a bit reversal.
    w = parity = 0
    for i in range(14):
        parity ^= (x >> i) & 1
        source = 13 - i if parity else (i + 1) % 14
        w |= ((x >> source) & 1) << i

    # Recompute parity on w and choose between w and its two-bit rotation.
    y = parity = 0
    for i in range(14):
        parity ^= (w >> i) & 1
        source = (i + 2 * parity) % 14
        y |= ((w >> source) & 1) << i
    return y
