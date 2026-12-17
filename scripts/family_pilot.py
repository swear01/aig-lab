"""Generate single-function specs and audit them against iwls-widths.csv.

python3 scripts/family_pilot.py > data/family-pilot.csv
python3 scripts/family_pilot.py --case umul-3
"""
import argparse
import csv
import hashlib
import sys
from pathlib import Path


def cases():
    # (family, independent input widths, output width, Python expression)
    for w in range(4, 9):
        yield "umul", (w, w), 2*w, "a * b"
        yield "modmul", (w, w), w, f"(a * b) % {(1 << w) - 1}"
        yield "saturating_add", (w, w), w, f"min(a + b, {(1 << w) - 1})"
        yield "absdiff", (w, w), w, "abs(a - b)"
    for w, shift in [(8, 2), (10, 3), (12, 4), (14, 5), (16, 6)]:
        yield "popcount", (w,), w.bit_length(), "a.bit_count()"
        yield "round_even", (w,), w-shift+1, f"round(a / {1 << shift})"
    for n, w in [(3, 2), (3, 3), (3, 4), (4, 3), (4, 4)]:
        args = ", ".join("abcd"[:n])
        yield "distinct", (w,)*n, 1, f"int(len({{{args}}}) == {n})"
        yield "maximum", (w,)*n, w, f"max({args})"


def make_spec(widths, expr):
    lines = ["def f(x: int) -> int:"]
    offset = 0
    for arg, w in zip("abcd", widths):
        lines.append(f"    {arg} = (x >> {offset}) & {(1 << w) - 1}")
        offset += w
    return "\n".join(lines + [f"    return {expr}"])


def oracle(family, widths, m, x):
    # Separate arithmetic implementation for the pilot's exhaustive self-check.
    w = widths[0]
    parts = []
    for width in widths:
        x, part = divmod(x, 2**width)
        parts.append(part)
    a, b = parts[0], parts[-1]
    if family in ("umul", "modmul"):
        product = sum(a << i for i in range(w) if (b >> i) & 1)
        if family == "umul":
            return product
        while product >= 2**w:
            hi, lo = divmod(product, 2**w)
            product = hi + lo
        return 0 if product == 2**w - 1 else product
    if family == "saturating_add":
        return 2**w - 1 if a + b >= 2**w else a + b
    if family == "absdiff":
        return b - a if b >= a else a - b
    if family == "popcount":
        return bin(a).count("1")
    if family == "round_even":
        scale = 2**(w - m + 1)
        q, r = divmod(a, scale)
        return q + int(2*r > scale or (2*r == scale and q % 2))
    if family == "distinct":
        return int(all(v != t for i, v in enumerate(parts) for t in parts[:i]))
    if family == "maximum":
        return sorted(parts)[-1]
    raise ValueError(family)


def audit(src, family, widths, m):
    n = sum(widths)
    # Only execute the fixed templates above. No candidate or external code.
    env = {}
    exec(src, env)
    values = [env["f"](x) for x in range(1 << n)]
    if not all(type(v) is int and 0 <= v < (1 << m) for v in values):
        raise ValueError("output width mismatch")
    for x, v in enumerate(values):
        if v != oracle(family, widths, m, x):
            raise ValueError(f"{family} mismatch at {x}")
    for i in range(n):
        if not any(v != values[x ^ (1 << i)] for x, v in enumerate(values)):
            raise ValueError(f"unused input {i}")
    rows = [bytes(48 + ((v >> j) & 1) for v in reversed(values)) for j in range(m)]
    return hashlib.sha256(b"\n".join(rows)).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", help="print one standalone function")
    args = parser.parse_args()
    with (Path(__file__).resolve().parent.parent / "data" / "iwls-widths.csv").open() as f:
        known = {}
        for row in csv.DictReader(f):
            known.setdefault(row["sha256_lf_no_final_newline"], []).append(
                row["edition"] + "/" + row["example"])
    counts = {}
    seen = set()
    out = csv.writer(sys.stdout, lineterminator="\n")
    if not args.case:
        out.writerow(["id", "operand_widths", "input_bits", "output_bits",
                      "expression", "truth_sha256", "iwls_matches"])
    for family, widths, m, expr in cases():
        counts[family] = counts.get(family, 0) + 1
        name = f"{family}-{counts[family]}"
        n = sum(widths)
        if n > 16:
            raise ValueError(name)
        src = make_spec(widths, expr)
        if args.case:
            if name == args.case:
                print(src)
                return
            continue
        h = audit(src, family, widths, m)
        if h in seen:
            raise ValueError(f"duplicate {name}")
        seen.add(h)
        out.writerow([name, "+".join(map(str, widths)), n, m, expr, h,
                      " ".join(known.get(h, []))])
    if args.case:
        parser.error("unknown case")


if __name__ == "__main__":
    main()
