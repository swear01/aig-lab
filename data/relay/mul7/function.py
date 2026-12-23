def f(x: int) -> int:
    return (x & 127) * ((x >> 7) & 127)
