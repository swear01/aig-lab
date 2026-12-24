"""Exact care-set resynthesis for combinational binary AIGs."""

from collections import Counter
import time

from bench.verify import _order, _parse


def encode(inputs, outputs, gates):
    """Drop dangling logic and renumber after a possibly non-local substitution."""
    order, depth = _order(inputs, outputs, gates)
    ids = {node: i for i, node in enumerate([0, *inputs, *order])}

    def lit(x):
        return 2 * ids[x >> 1] + (x & 1)

    data = bytearray(f"aig {len(ids)-1} {len(inputs)} 0 {len(outputs)} {len(order)}\n", "ascii")
    for x in outputs:
        data.extend(f"{lit(x)}\n".encode())
    for node in order:
        a, b = sorted(map(lit, gates[node]), reverse=True)
        for delta in (2 * ids[node] - a, a - b):
            while delta >= 128:
                data.append(delta & 127 | 128)
                delta >>= 7
            data.append(delta)
    return bytes(data), len(order), depth


class Window:
    def __init__(self, graph):
        self.inputs, self.outputs, self.gates = _parse(graph)
        self.order, self.depth = _order(self.inputs, self.outputs, self.gates)
        self.mask = (1 << (1 << len(self.inputs))) - 1
        self.tables = {0: 0}
        self.level = {0: 0}
        self.users = Counter(x >> 1 for x in self.outputs)
        for i, var in enumerate(self.inputs):
            stride = 1 << i
            self.tables[var] = (self.mask // ((1 << stride) + 1)) << stride
            self.level[var] = 0
        for k in self.order:
            a, b = self.gates[k]
            self.users.update((a >> 1, b >> 1))
            self.tables[k] = self.read(a) & self.read(b)
            self.level[k] = 1 + max(self.level[a >> 1], self.level[b >> 1])

    def read(self, x):
        return self.tables[x >> 1] ^ (self.mask if x & 1 else 0)

    def care(self, *nodes):
        changed = {node: self.tables[node] ^ self.mask for node in nodes}

        def read(x):
            return changed.get(x >> 1, self.tables[x >> 1]) ^ (self.mask if x & 1 else 0)

        for k in self.order:
            a, b = self.gates[k]
            if a >> 1 in changed or b >> 1 in changed:
                value = read(a) & read(b)
                if value != self.tables[k]:
                    changed[k] = value
        care = 0
        for x in self.outputs:
            k = x >> 1
            if k in changed:
                care |= self.tables[k] ^ changed[k]
        return care

    def replace(self, node, pair, outer, phase):
        gates = self.gates.copy()
        fresh = max(gates) + 1
        if len(pair) == 1:
            result = pair[0]
        else:
            gates[fresh] = pair
            result = 2 * fresh
            if outer is not None:
                gates[fresh + 1] = outer, result ^ 1
                result += 2

        def sub(x):
            return result ^ phase ^ (x & 1) if x >> 1 == node else x

        for k in self.order:
            a, b = gates[k]
            gates[k] = sub(a), sub(b)
        return encode(self.inputs, [sub(x) for x in self.outputs], gates)

    def factors(self, pool, ones, zeros):
        """Each factor must cover every required one. Only zeros remain to test."""
        for k in pool:
            table = self.tables[k]
            if table & ones == ones:
                yield 2 * k, table & zeros
            if not table & ones:
                yield 2 * k + 1, zeros ^ (table & zeros)

    def search(self, cfg, rng, mode, deadline, stats, pairs):
        order = self.order.copy()
        rng.shuffle(order)
        # Prefer fanins likely to become dangling after resynthesis.
        order.sort(key=lambda k: all(self.users[x >> 1] > 1 for x in self.gates[k]))
        fallback = None
        for node in order[:cfg["targets"]]:
            if time.monotonic() >= deadline:
                break
            stats["targets"] += 1
            level = self.level[node]
            pool = [k for k in self.tables if k != node and self.level[k] <= level]
            if len(pool) > cfg["divisors"]:
                pool = rng.sample(pool, cfg["divisors"])
            care = self.care(node)
            ones = self.tables[node] & care
            zeros = care ^ ones
            if not ones or not zeros:
                return self.replace(node, (int(bool(ones)),), None, 0), "delete"
            for phase, (yes, no) in enumerate(((ones, zeros), (zeros, ones))):
                factors = list(self.factors(pool, yes, no))
                for lit, residual in factors:
                    if not residual:
                        return self.replace(node, (lit,), None, phase), "delete"
                if mode == "delete":
                    continue
                factors = [(x, r) for x, r in factors if self.level[x >> 1] < level]
                rng.shuffle(factors)
                # x & y, or outer & ~(x & y). In the latter case only assignments
                # with outer=1 matter, and the inner conjunction has reversed phase.
                for outer, inner in self.windows(pool, factors, yes, level, cfg):
                    if time.monotonic() >= deadline:
                        break
                    for a, b in pairs(inner, stats, deadline):
                        if outer is None and not phase and {a, b} == set(self.gates[node]):
                            continue
                        trial = self.replace(node, (a, b), outer, phase)
                        if trial[1] < len(self.order):
                            return trial, "shrink"
                        equal = trial[1] == len(self.order)
                        if fallback is None and (mode == "walk" or (mode == "neutral" and equal)):
                            fallback = trial, "neutral" if trial[1] == len(self.order) else "grow"
                        break
        return fallback

    def windows(self, pool, factors, yes, level, cfg):
        yield None, factors
        if level < 2:
            return
        shallow = [k for k in pool if self.level[k] + 2 <= level]
        for outer, residual in factors[:cfg["outer_literals"]]:
            yield outer, list(self.factors(shallow, residual, yes))


def cpu_pairs(inner, stats, deadline):
    for i, (a, left) in enumerate(inner):
        if time.monotonic() >= deadline:
            break
        for j in range(i):
            b, right = inner[j]
            stats["pairs"] += 1
            if not left & right:
                yield a, b
