"""Optional exact CPU post-pass on one verified baseline graph, outside its budget."""

import argparse
import hashlib
import json
from pathlib import Path
import time

from bench.verify import _order, _parse, verify
from harness.common import ROOT


def substitute(graph):
    """Replace one AND by an existing literal without increasing depth, or return None."""
    inputs, outputs, gates = _parse(graph)
    order, _ = _order(inputs, outputs, gates)
    mask = (1 << (1 << len(inputs))) - 1
    values = {0: 0}
    for i, var in enumerate(inputs):
        stride = 1 << i
        values[var] = (mask // ((1 << stride) + 1)) << stride
    levels = dict.fromkeys(values, 0)
    fanouts = {k: set() for k in order}

    def read(x):
        return values[x >> 1] ^ (mask if x & 1 else 0)

    for k in order:
        a, b = gates[k]
        values[k] = read(a) & read(b)
        levels[k] = 1 + max(levels[a >> 1], levels[b >> 1])
        for var in (a >> 1, b >> 1):
            if var in fanouts:
                fanouts[var].add(k)

    original = values
    for pos, node in enumerate(order):
        # Flip this signal on every assignment. Recompute all affected paths
        # together: independently propagating care masks misses reconvergence.
        values = original.copy()
        values[node] ^= mask
        changed = fanouts[node].copy()
        for k in order[pos + 1:]:
            if k in changed:
                a, b = gates[k]
                values[k] = read(a) & read(b)
                if values[k] != original[k]:
                    changed.update(fanouts[k])
        care = 0
        for lit in outputs:
            care |= values[lit >> 1] ^ original[lit >> 1]
        target = original[node] & care
        opposite = target ^ care
        for var, table in original.items():
            # Every descendant is strictly deeper, so even a later ID is safe.
            if var == node or levels[var] > levels[node]:
                continue
            masked = table & care
            if masked == target or masked == opposite:
                replacement = 2 * var + int(masked != target)
                return rewire(inputs, outputs, gates, node, replacement)
    return None


def rewire(inputs, outputs, gates, node, replacement):
    def sub(lit):
        return replacement ^ (lit & 1) if lit >> 1 == node else lit

    outputs = [sub(x) for x in outputs]
    gates = {k: (sub(a), sub(b)) for k, (a, b) in gates.items()}
    order, _ = _order(inputs, outputs, gates)
    lines = [f"aag {max([0, *inputs, *order])} {len(inputs)} 0 {len(outputs)} {len(order)}"]
    lines.extend(str(2 * x) for x in inputs)
    lines.extend(map(str, outputs))
    lines.extend(f"{2*k} {gates[k][0]} {gates[k][1]}" for k in order)
    return ("\n".join(lines) + "\n").encode()


def polish(graph, truth, case, max_ands):
    dims = case["inputs"], case["outputs"]
    current = verify(graph, truth, dimensions=dims)
    if not current["equivalent"] or current["depth"] > case["depth"] or current["ands"] > max_ands:
        raise ValueError("expected an equivalent graph within the depth and size limits")
    trace = [current]
    while candidate := substitute(graph):
        result = verify(candidate, truth, dimensions=dims)
        if not result["equivalent"] or result["depth"] > current["depth"] or result["ands"] >= current["ands"]:
            raise ValueError("invalid substitution")
        trace.append(result)
        graph, current = candidate, result
    return graph, trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("case", "truth", "graph", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--max-ands", type=int, required=True)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(ROOT):
        parser.error("--out must be outside the repository")
    start, cpu = time.monotonic(), time.process_time()
    source, truth = args.graph.read_bytes(), args.truth.read_bytes()
    case = json.loads(args.case.read_bytes())
    graph, trace = polish(source, truth, case, args.max_ands)
    args.out.mkdir(parents=True, mode=0o700)
    (args.out / "result.aiger").write_bytes(graph)
    report = dict(trace=trace, case=case, source_sha256=hashlib.sha256(source).hexdigest(),
                  truth_sha256=hashlib.sha256(truth).hexdigest(), max_ands=args.max_ands, cpu_seconds=time.process_time() - cpu,
                  wall_seconds=time.monotonic() - start, gpu_seconds=0)
    (args.out / "run.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
