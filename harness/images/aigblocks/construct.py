"""Build graphs from a function's structure or truth tables.

Truth tables are one Python int per output: bit x is the output on packed
input x, input i being bit i of x.
"""

from functools import reduce
import random

from aigtools import Aig
import aigwords
import taskaig

from .core import ToolError, load, result, run, workdir
from .measure import score


class Gates(aigwords.Builder):
    """The aigwords builder (and_, or_, xor, mux, adders, ...) with graph embedding.

        b = Gates(8)
        x = b.words[0]
        b.output(b.mux(x[0], x[1], x[2]))
        g = b.aig()
    """

    def embed(self, graph, inputs=None, replace=None):
        """Copy a graph in and return its output literals.

        inputs are the literals that drive the graph's inputs (default: this builder's
        inputs in order). replace maps a gate variable of graph to a function that gets
        the dict of copied literals and returns the literal to use instead.
        """
        graph = load(graph)
        if inputs is None:
            inputs = [literal for word in self.words for literal in word][:len(graph.inputs)]
        if len(inputs) != len(graph.inputs):
            raise ValueError(f"the graph has {len(graph.inputs)} inputs, got {len(inputs)}")
        copied = {0: 0, **dict(zip(graph.inputs, inputs))}

        def literal(old):
            return copied[old >> 1] ^ (old & 1)

        for node in graph.order:
            if replace and node in replace:
                copied[node] = replace[node](copied)
            else:
                a, b = graph.gates[node]
                copied[node] = self.and_(literal(a), literal(b))
        return [literal(out) for out in graph.outputs]


def _build(n, outputs):
    builder = Gates(n)
    builder.output(outputs(builder, builder.words[0]))
    return builder.aig()


def _mask(n, v):
    """Table of input v over n inputs."""
    block = ((1 << (1 << v)) - 1) << (1 << v)
    return reduce(lambda t, k: t | t << (1 << k), range(v + 1, n), block)


def cofactors(table, n, v):
    """Return (f with input v = 0, f with input v = 1), both still over n inputs."""
    mask, shift = _mask(n, v), 1 << v
    low, high = table & ~mask, table & mask
    return low | low << shift, high | high >> shift


def tables_of(source):
    """Return (n, tables) from a graph, a graph file, or "task" for /task/function.py."""
    if source == "task":
        n, m, _, function = taskaig.task_function()
        rows = [0] * m
        for x in range(1 << n):
            value = function(x)
            for i in range(m):
                if value >> i & 1:
                    rows[i] |= 1 << x
        return n, rows
    graph = load(source)
    n, full = len(graph.inputs), (1 << (1 << len(graph.inputs))) - 1
    return n, [row & full for row in graph.simulate(0, 1 << n)]


def from_task(flow=None, task="/task", timeout=None):
    """Truth-table graph of the task function, built by ABC (see taskaig)."""
    with workdir() as work:
        try:
            taskaig.build(work / "out.aig", task, flow or taskaig.DEFAULT_FLOW, timeout=timeout)
        except Exception as error:
            raise ToolError(f"taskaig: {error}") from None
        return load(work / "out.aig")


def _expand(n, rows, order, combine):
    """Cofactor recursion with shared subfunctions. combine(b, x, low, high, rec) builds one node."""
    if sorted(order) != list(range(n)):
        raise ValueError(f"order must be a permutation of 0..{n - 1}")
    full = (1 << (1 << n)) - 1

    def outputs(b, x):
        memo = {0: 0, full: 1}

        def rec(table, level):
            if table in memo:
                return memo[table]
            if table ^ full in memo:
                return memo[table ^ full] ^ 1
            low, high = cofactors(table, n, order[level])
            if low == high:
                lit = rec(low, level + 1)
            else:
                lit = combine(b, x[order[level]], low, high, lambda t: rec(t, level + 1))
            memo[table] = lit
            return lit

        return [rec(row, 0) for row in rows]

    return _build(n, outputs)


def from_bdd(n, rows, order=None):
    """Multiplexer graph of the reduced BDD. order lists the inputs from the root down."""
    return _expand(n, rows, order or list(range(n - 1, -1, -1)),
                   lambda b, x, low, high, rec: b.mux(x, rec(high), rec(low)))


def from_davio(n, rows, order=None):
    """XOR/AND graph (positive Davio, the shared form of ANF / Reed-Muller)."""
    return _expand(n, rows, order or list(range(n - 1, -1, -1)),
                   lambda b, x, low, high, rec: b.xor(rec(low), b.and_(x, rec(low ^ high))))


def cubes(n, row):
    """Irredundant cover of one table as a list of cubes, each a list of (input, value)."""
    def isop(lower, upper, top):
        if not lower:
            return 0, []
        if upper == (1 << (1 << n)) - 1:
            return upper, [[]]
        v = top - 1
        low0, low1 = cofactors(lower, n, v)
        up0, up1 = cofactors(upper, n, v)
        while low0 == low1 and up0 == up1:
            v -= 1
            low0, low1 = cofactors(lower, n, v)
            up0, up1 = cofactors(upper, n, v)
        t0, c0 = isop(low0 & ~up1, up0, v)
        t1, c1 = isop(low1 & ~up0, up1, v)
        rest, c2 = isop(low0 & ~t0 | low1 & ~t1, up0 & up1, v)
        mask = _mask(n, v)
        found = [cube + [(v, 0)] for cube in c0] + [cube + [(v, 1)] for cube in c1] + c2
        return t0 & ~mask | t1 & mask | rest, found

    return isop(row, row, n)[1]


def from_sop(n, rows):
    """Irredundant sum of products (Minato-Morreale) with shared cofactors, either polarity."""
    full = (1 << (1 << n)) - 1

    def outputs(b, x):
        memo = {}

        def isop(lower, upper, top):
            """Return (table, literal) of a cover between lower and upper over inputs < top."""
            if not lower:
                return 0, 0
            if upper == full:
                return full, 1
            if (lower, upper) not in memo:
                v = top - 1
                low0, low1 = cofactors(lower, n, v)
                up0, up1 = cofactors(upper, n, v)
                while low0 == low1 and up0 == up1:
                    v -= 1
                    low0, low1 = cofactors(lower, n, v)
                    up0, up1 = cofactors(upper, n, v)
                t0, l0 = isop(low0 & ~up1, up0, v)
                t1, l1 = isop(low1 & ~up0, up1, v)
                rest, l2 = isop(low0 & ~t0 | low1 & ~t1, up0 & up1, v)
                mask = _mask(n, v)
                cover = t0 & ~mask | t1 & mask | rest
                memo[lower, upper] = cover, b.any_([b.and_(x[v] ^ 1, l0), b.and_(x[v], l1), l2])
            return memo[lower, upper]

        def best(row):
            plain = isop(row, row, n)[1]
            inverted = isop(row ^ full, row ^ full, n)[1] ^ 1
            return min((plain, inverted), key=b.level)

        return [best(row) for row in rows]

    return _build(n, outputs)


def from_shannon(n, rows, v, build=from_bdd):
    """Split on input v, build each cofactor with build(n, rows) and join them with a multiplexer."""
    low, high = zip(*(cofactors(row, n, v) for row in rows))
    parts = build(n, list(low)), build(n, list(high))

    def outputs(b, x):
        zero, one = (b.embed(part) for part in parts)
        return [b.mux(x[v], h, l) for l, h in zip(zero, one)]

    return _build(n, outputs)


def _swapped(table, n, u, v):
    """Table after exchanging inputs u and v."""
    a, b = _mask(n, u), _mask(n, v)
    shift = (1 << v) - (1 << u)
    only_u, only_v = table & a & ~b, table & b & ~a
    return table & ~(a ^ b) | only_u << shift | only_v >> shift


def symmetric_groups(n, rows):
    """Groups of inputs (size 2 or more) that every output treats alike, largest first."""
    groups = []
    for v in range(n):
        for group in groups:
            if all(_swapped(row, n, group[0], v) == row for row in rows):
                group.append(v)
                break
        else:
            groups.append([v])
    return sorted((g for g in groups if len(g) > 1), key=len, reverse=True)


def from_symmetric(n, rows, group=None):
    """Count the ones of a symmetric input group, then select the cofactor for that count."""
    if group is None:
        groups = symmetric_groups(n, rows)
        if not groups:
            raise ValueError("the function has no symmetric inputs")
        group = groups[0]
    elif (len(set(group)) != len(group) or not group or not all(0 <= v < n for v in group)
          or any(_swapped(row, n, *sorted((group[0], v))) != row for v in group[1:] for row in rows)):
        raise ValueError("group must be distinct inputs that every output treats alike")
    parts = []
    for ones in range(len(group) + 1):
        picked = list(rows)
        for k, v in enumerate(group):
            picked = [cofactors(row, n, v)[k < ones] for row in picked]
        parts.append(from_bdd(n, picked))

    def outputs(b, x):
        count = b.popcount([x[v] for v in group])
        choices = [b.embed(part) for part in parts]
        return b.choose(count, choices)

    return _build(n, outputs)


def order_search(build, n, seconds, seed=0, key=score, limit=None):
    """Try input orders with build(order) -> graph for some seconds. Return (order, graph)."""
    from .search import Budget

    rng, budget = random.Random(seed), Budget(seconds)
    best_order = list(range(n - 1, -1, -1))
    best = build(best_order)
    while not budget.expired():
        order = best_order[:]
        if rng.random() < 0.3:
            rng.shuffle(order)
        else:
            i, j = rng.sample(range(n), 2) if n > 1 else (0, 0)
            order[i], order[j] = order[j], order[i]
        graph = build(order)
        if key(graph, limit) <= key(best, limit):
            best_order, best = order, graph
    return best_order, best
