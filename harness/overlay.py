"""One graph for every depth out of many graphs of the same function.

All graphs are laid over each other: nodes that compute the same function of the inputs, or its inverse, become one
node with every way to build it. For each depth limit the cheapest ways are then picked from the outputs down, so an
output that is not critical takes a small cone from one graph while a critical one takes a shallow cone from another.
"""

import math

# most inputs (every node keeps a table of 2^inputs bits), passes that estimate how often a node is shared (0 builds
# nothing), most levels above the least depth
SETTINGS = {"inputs", "passes", "levels"}


def _lay(graphs, inputs):
    """({node: ways to build it as two literals}, output literals). Inputs are nodes 1 to n, in order."""
    size = 1 << inputs
    full = (1 << size) - 1
    patterns = [full // ((1 << (2 << i)) - 1) * ((1 << (1 << i)) - 1) << (1 << i) for i in range(inputs)]
    ids, ways, result = {0: 0, **{p: i + 1 for i, p in enumerate(patterns)}}, {}, None
    for order, gates, outputs in graphs:
        tables = {0: 0, **{i + 1: p for i, p in enumerate(patterns)}}
        literal = {i: 2 * i for i in range(inputs + 1)}
        for node in order:
            a, b = gates[node]
            table = (tables[a >> 1] ^ full * (a & 1)) & (tables[b >> 1] ^ full * (b & 1))
            tables[node] = table
            flip = table & 1  # row 0 of a stored function is 0
            own = ids.setdefault(table ^ full * flip, len(ids))
            literal[node] = 2 * own | flip
            left, right = literal[a >> 1] ^ a & 1, literal[b >> 1] ^ b & 1
            if own > inputs and left > 1 and right > 1 and own not in (left >> 1, right >> 1):
                ways.setdefault(own, {})[min(left, right), max(left, right), flip] = None
        found = [literal[o >> 1] ^ o & 1 for o in outputs]
        if result not in (None, found):
            raise ValueError("the graphs compute different functions")
        result = found
    return {k: list(w) for k, w in ways.items()}, result


def _prices(ways, shared, count, depth):
    """prices[t][node]: estimated ANDs for the node by level t"""
    prices = [[0 if k not in ways else math.inf for k in range(count)]]
    for _ in range(depth):
        old = prices[-1]
        new = old[:]
        for k, choices in ways.items():
            best = min(old[a >> 1] + old[b >> 1] for a, b, _ in choices)
            if best < math.inf:
                new[k] = min(old[k], (1 + best) / shared.get(k, 1))
        prices.append(new)
    return prices


def _pick(ways, prices, roots, depth):
    """{node: way} for the cone of the roots within this depth"""
    due, picked, waiting = dict.fromkeys(roots, depth), {}, [set() for _ in range(depth + 1)]
    waiting[depth] = set(roots)
    for t in range(depth, 0, -1):
        old = prices[t - 1]

        def price(way):
            nodes = way[0] >> 1, way[1] >> 1
            if max(old[k] for k in nodes) == math.inf:
                return math.inf
            return sum(0 if due.get(k, depth + 1) < t else old[k] for k in nodes)
        for k in sorted(waiting[t], key=lambda k: (-prices[t][k], k)):
            if due[k] == t:
                picked[k] = min(ways[k], key=price)
                for x in {picked[k][0] >> 1, picked[k][1] >> 1} & ways.keys():
                    if due.get(x, depth + 1) >= t:
                        due[x] = t - 1
                        waiting[t - 1].add(x)
    used, stack = {}, list(roots)
    while stack:
        k = stack.pop()
        if k not in used:
            used[k] = picked[k]
            stack += [x >> 1 for x in picked[k][:2] if x >> 1 in ways]
    return used


def starts(graphs, inputs, config, builder):
    """Yield (graph, its depth limit) from the least depth up. Every graph is (nodes in order, gates, outputs)."""
    if inputs > config["inputs"] or not config["passes"] or len(graphs) < 2:
        return
    ways, outputs = _lay(graphs, inputs)
    roots = sorted({o >> 1 for o in outputs} & ways.keys())
    if not roots:
        return
    count = max(max(ways), inputs) + 1
    uses = [0] * count
    for choices in ways.values():
        for k in {x >> 1 for a, b, _ in choices for x in (a, b)}:
            uses[k] += 1
    shared, known = {k: max(1, uses[k]) for k in ways}, []
    deepest = 0
    for order, gates, _ in graphs:
        level = {}
        for k in order:
            level[k] = 1 + max(level.get(x >> 1, 0) for x in gates[k])
        deepest = max(deepest, *level.values())
    for step in range(config["passes"]):
        prices = _prices(ways, shared, count, deepest)
        least = next(t for t, row in enumerate(prices) if all(row[k] < math.inf for k in roots))
        last = min(deepest, least + config["levels"])
        known.append([_pick(ways, prices, roots, t) for t in range(least, last + 1)])
        uses, total = {}, len(known[-1])
        for used in known[-1]:
            for way in used.values():
                for x in way[:2]:
                    uses[x >> 1] = uses.get(x >> 1, 0) + 1 / total
        shared = {k: max(1, (shared[k] + 2 * uses.get(k, 0)) / 3) for k in ways}
    for t, tries in enumerate(zip(*known), least):
        used = min(tries, key=len)
        b, built = builder(), {i: 2 * i for i in range(inputs + 1)}
        stack = list(roots)
        while stack:
            k = stack[-1]
            missing = [x >> 1 for x in used[k][:2] if x >> 1 not in built] if k not in built else []
            stack += missing
            if not missing:
                stack.pop()
                if k not in built:
                    x, y, flip = used[k]
                    built[k] = b.and_(built[x >> 1] ^ x & 1, built[y >> 1] ^ y & 1) ^ flip
        b.output([built[o >> 1] ^ o & 1 for o in outputs])
        yield b, t
