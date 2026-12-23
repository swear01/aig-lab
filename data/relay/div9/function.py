def f(x: int) -> int:
    return (x & 511) // ((x >> 9) & 511) if ((x >> 9) & 511) else 511
