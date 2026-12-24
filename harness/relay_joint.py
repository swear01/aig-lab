"""Correlated two-root substitutions over the complete set of input assignments."""

from collections import defaultdict
import time

from harness.relay_logic import cpu_pairs, encode


def root_pairs(w, width):
    """Nearby, independent roots: siblings or consumers of a common signal."""
    support = {}
    consumers = defaultdict(list)
    pairs = set()
    for node in w.order:
        a, b = (x >> 1 for x in w.gates[node])
        support[node] = (support.get(a, 0) | support.get(b, 0) | (1 << a) | (1 << b))
        if a in w.gates and b in w.gates:
            pairs.add((a, b))
        for child in (a, b):
            if child:
                # Do not materialize a quadratic clique for a high-fanout signal.
                for sibling in consumers[child][-width:]:
                    pairs.add((node, sibling))
                consumers[child].append(node)
    return [(a, b) for a, b in sorted(pairs) if a != b and
            not (support[a] >> b & 1 or support[b] >> a & 1)]


def apply(w, a, b, first, second):
    gates = w.gates.copy()
    replacements = {}
    for node, (args, phase) in ((a, first), (b, second)):
        if len(args) == 1:
            lit = args[0]
        else:
            new = max(gates) + 1
            gates[new] = args
            lit = 2 * new
        replacements[node] = lit ^ phase

    def sub(x):
        return replacements.get(x >> 1, x & ~1) ^ (x & 1)

    for k in w.order:
        x, y = gates[k]
        gates[k] = sub(x), sub(y)
    return encode(w.inputs, [sub(x) for x in w.outputs], gates)


def candidates(w, pool, node, target, care, deadline, stats):
    """A literal or a phased AND matching specified bits of one root."""
    products = []
    for invert in (0, 1):
        ones = (target ^ (w.mask if invert else 0)) & care
        factors = []
        for lit, residual in w.factors(pool, ones, care ^ ones):
            if not residual and not invert:
                yield (lit,), 0
            if lit > 1 and w.level[lit >> 1] < w.level[node]:
                factors.append((lit, residual))
        products.append(factors)
    for invert, factors in enumerate(products):
        for x, y in cpu_pairs(factors, stats, deadline):
            if x >> 1 != y >> 1 and {x, y} != set(w.gates[node]):
                yield (x, y), invert


def search(w, cfg, rng, deadline, stats):
    """Find a correlated move that cannot be made one root at a time."""
    pairs = root_pairs(w, cfg["joint_windows"])
    rng.shuffle(pairs)
    neutral = None
    for a, b in pairs[:cfg["joint_windows"]]:
        if time.monotonic() >= deadline:
            break
        stats["windows"] += 1
        ca, cb, both = w.care(a), w.care(b), w.care(a, b)
        for u, v, cu, cv in ((a, b, ca, cb), (b, a, cb, ca)):
            # Even if the cones reconverge, four simulations describe every
            # possible pair of root values on each input assignment.
            # Where flipping u fails with either v value, u must stay put.
            if not cu & ~both:
                continue
            level = min(w.level[u], w.level[v])
            pool = [k for k in w.tables if k not in (u, v) and w.level[k] <= level]
            if len(pool) > cfg["divisors"]:
                pool = rng.sample(pool, cfg["divisors"])
            rng.shuffle(pool)
            local = {x >> 1 for x in (*w.gates[u], *w.gates[v])}
            pool.sort(key=lambda k: k not in local)
            original = w.tables[u]
            tried = 0
            for first in candidates(w, pool, u, original, cu & both, deadline, stats):
                if time.monotonic() >= deadline or tried >= cfg["joint_literals"]:
                    break
                args, phase = first
                value = w.read(args[0])
                if len(args) == 2:
                    value &= w.read(args[1])
                delta = original ^ value ^ (w.mask if phase else 0)
                must_flip = delta & cu
                # A repair is impossible if both v choices fail. The first
                # care filter already excludes those bits; guard the handoff too.
                if not must_flip or must_flip & both:
                    continue
                tried += 1
                # If u changes, failing the double flip forbids changing v;
                # elsewhere the single-flip care of v applies as usual.
                must_keep = (delta & both) | (cv & ~delta)
                target = w.tables[v] ^ must_flip
                for second in candidates(w, pool, v, target, must_keep | must_flip, deadline, stats):
                    trial = apply(w, u, v, first, second)
                    if trial[1] < len(w.order):
                        return trial, "joint_shrink"
                    if neutral is None:
                        neutral = trial, "joint_neutral"
                    # Bound re-encoding cost: keep only the first repair per first root candidate.
                    break
    return neutral
