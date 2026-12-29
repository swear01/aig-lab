"""Search local compressor choices, rebuilding timed carry trees after each mutation."""
from functools import partial
import math
import random

from bench.verify import verify
from harness import function_aig as fa


class Plan:
    """Keys address a sum, column and cell, not literal ids (which change on rebuild)."""
    def __init__(self, genes, slacks):
        self.genes = genes
        self.slacks = slacks
        self.options = {}
        self.sums = 0

    def choose(self, key, values):
        self.options[key] = values
        gene = self.genes.get(key, values[0])
        return gene if gene in values else values[0]

    def mutate(self, rng):
        key = rng.choice(list(self.options))
        values = self.options[key]
        old = self.choose(key, values)
        return self.genes | {key: rng.choice([v for v in values if v != old])}


class Compressor(fa.Circuit):
    def __init__(self, inputs, style, *, plan):
        super().__init__(inputs, style)
        self.plan = plan

    def _columns(self, columns, constant=0):
        b, plan = self.b, self.plan
        if max(map(len, columns)) <= 2:
            return super()._columns(columns, constant)
        index = plan.sums
        plan.sums += 1
        work = [[t for t in col if t] + [1] * ((constant >> i) & 1) for i, col in enumerate(columns)]
        rows = [[], []]
        for i, col in enumerate(work):
            cell = 0
            while len(col) >= 2:
                key = index, i, cell
                if len(col) == 2 and not plan.choose((*key, "reduce"), (False, True)):
                    break
                col.sort(key=b.level)
                full = len(col) > 2 and plan.choose((*key, "full"), (True, False))
                # Rotate which arrival is held back. Pair the earlier two first.
                count = 3 if full else 2
                if len(col) > count:
                    skip = plan.choose((*key, "skip"), range(count, -1, -1))
                    col.append(col.pop(skip))
                x, y, *tail = col[:count]
                del col[:count]
                fast = full and plan.choose((*key, "fast"), (True, False))
                total, carry = self._cell(x, y, tail[0] if full else None, fast)
                col.append(total)
                if carry and i + 1 < len(work):
                    work[i + 1].append(carry)
                cell += 1
            for row in rows:
                row.append(col.pop() if col else 0)
        slack = plan.choose((index, "slack"), plan.slacks)
        early, b.early = b.early, True
        try:
            # Interval DP uses actual arrival levels and shares already built prefixes.
            return b._timed(*rows, 0, slack)[0]
        finally:
            b.early = early


def candidates(source, case, choices, graphs, *, cfg, truth, scratch):
    # Start at the shallowest ordinary (non-recoded) product in the fixed menu.
    starts = [(g["depth"], g["ands"], s) for g in graphs.values() for s in g["styles"]
              if "multiplier" in s and s["multiplier"] != "radix4"]
    if not starts:
        return
    depth, _, base = min(starts, key=lambda s: s[:2])
    style = {k: v[0] for k, v in choices.items()} | base
    rng = random.Random(cfg["seed"])
    best = {}
    for offset in cfg["depth_offsets"]:
        current = None
        for step in range(cfg["steps"]):
            plan = Plan(current.mutate(rng) if current else {}, cfg["slacks"])
            graph = fa.build(source, case, style, circuit_type=partial(Compressor, plan=plan))
            if not plan.sums:
                return
            graph.write(scratch)
            report = verify(scratch.read_bytes(), truth, dimensions=(case["inputs"], case["outputs"]))
            scratch.unlink()
            if not report["equivalent"]:
                raise ValueError("compressor search changed the function")
            d, a = report["depth"], report["ands"]
            if d not in best or a < best[d][0]:
                best[d] = a, graph, dict(truth="structure", offset=offset, step=step, sums=plan.sums)
            cost = a + cfg["penalty"] * max(0, d - depth - offset)
            temp = cfg["temperature"] * cfg["cooling"] ** step
            if current is None or cost <= energy or rng.random() < math.exp((energy - cost) / temp):
                current, energy = plan, cost
    smallest = math.inf
    for d, (a, graph, tag) in sorted(best.items()):
        if a < smallest:
            yield graph, tag
            smallest = a


def compile_case(case_dir, truth, config, out, *, cfg):
    return fa.compile_case(case_dir, truth, config, out, extra=partial(
        candidates, cfg=cfg, truth=truth, scratch=out / "trial.aig"))
