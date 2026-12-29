"""Synthetic CPU-only resub comparison, in the worker container."""
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess


def compare():
    # Multi-output XOR chain: enough roots to exercise the parallel dispatcher.
    n = 12
    outputs, gates = [], []
    def gate(a, b):
        lit = 2 * (n + len(gates) + 1)
        gates.append(f"{lit} {a} {b}")
        return lit
    x = 2
    for i in range(320):
        y = 4 + 2 * (i % (n - 1))
        x = gate(gate(x, y ^ 1) ^ 1, gate(x ^ 1, y) ^ 1) ^ 1
        outputs.append(x)
    lines = [f"aag {n + len(gates)} {n} 0 {len(outputs)} {len(gates)}",
             *map(str, range(2, 2*n + 1, 2)), *map(str, outputs), *gates]
    Path('chain.aag').write_text('\n'.join(lines) + '\n')
    mask = sorted(os.sched_getaffinity(0))
    runs = {1: [], 2: []}
    hashes = set()
    for index, cores in enumerate((1, 2, 2, 1, 1, 2)):
        os.sched_setaffinity(0, mask[:cores])
        out = Path(f"cmp{index}")
        subprocess.run(["aig", "run", "resub -K 12 -N 2", "chain.aag", "--out", out], check=True)
        result = json.loads((out / "summary.json").read_text())
        runs[cores].append(result['cpu_seconds'])
        print(cores, result['steps'][0]['threads'], result['cpu_seconds'])
        hashes.add(tuple(hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(out.glob('*.aig'))))
    assert len(hashes) == 1
    print("identical; CPU ratio", statistics.median(runs[2])/statistics.median(runs[1]))


if __name__ == "__main__":
    compare()
