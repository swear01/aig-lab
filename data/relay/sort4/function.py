"""Four 4-bit numbers in ascending order, smallest in the low bits."""


def f(x: int) -> int:
    v = [x >> 4 * i & 15 for i in range(4)]
    for i, j in ((0, 1), (2, 3), (0, 2), (1, 3), (1, 2)):
        v[i], v[j] = (v[i], v[j]) if v[i] < v[j] else (v[j], v[i])
    return v[0] | v[1] << 4 | v[2] << 8 | v[3] << 12
