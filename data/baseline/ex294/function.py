"""16-bit data-dependent rotation mix followed by cyclic chi."""


def rol16(x: int, count: int) -> int:
    count %= 16
    return ((x << count) | (x >> (16 - count))) & 0xffff


def f(x: int) -> int:
    lo, hi = x & 15, x >> 12
    mixed = (rol16(x, lo) ^ rol16(x, -hi)) | rol16(x, lo ^ hi)
    return mixed ^ (~rol16(mixed, -1) & rol16(mixed, -2))
