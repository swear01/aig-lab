"""15-bit data-dependent rotation mix followed by cyclic chi."""


def rol15(x: int, count: int) -> int:
    count %= 15
    return ((x << count) | (x >> (15 - count))) & 0x7fff


def f(x: int) -> int:
    lo, hi = x & 15, x >> 11
    mixed = (rol15(x, lo) ^ rol15(x, 15 - hi)) | rol15(x, lo ^ hi)
    return mixed ^ (~rol15(mixed, 14) & rol15(mixed, 13))
