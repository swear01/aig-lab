"""Trade depth against ANDs under a depth limit."""

from .construct import cubes, from_bdd, from_sop, tables_of
from .core import DepthError, ToolError, load
from .local import window
from .measure import check, critical, score
from .search import Budget
from .transforms import apply

FIX_STEPS = ("sop-k6", "dsd", "dch-sop", "lut4-depth")
SHRINK_STEPS = ("compress", "resyn2rs-dc2", "remap-k6")


def depth_fix(graph, limit, how=FIX_STEPS, timeout=None):
    """Bring a graph to depth <= limit, trying each step of how and keeping the smallest success.

    The steps also run on each other's results. "gpu:rewrite -d --rounds 0" is a GPU step
    for this. Raises DepthError, with the shallowest graph, when no step reaches the limit.
    """
    graph, budget = load(graph), Budget(timeout)
    if graph.depth <= limit:
        return graph
    best, current, errors = graph, graph, []
    for step in how:
        if budget.expired():
            break
        try:
            candidate = apply(current, step, None, budget.left())
        except ToolError as error:
            errors.append(str(error))
            continue
        if score(candidate, limit) < score(best, limit):
            best = candidate
        if candidate.depth < current.depth:
            current = candidate
    if best.depth <= limit:
        return best
    raise DepthError(f"depth {best.depth} is still over {limit}" + (f"; {errors[-1]}" if errors else ""), best)


def shrink_under(graph, limit, steps=SHRINK_STEPS, timeout=None, on_improve=None):
    """Remove ANDs without going over the depth limit: repeat steps until none helps."""
    best, budget = load(graph), Budget(timeout)
    if best.depth > limit:
        raise ValueError(f"depth {best.depth} is over {limit}: run depth_fix first")
    improved, ran, errors = True, 0, []
    while improved and not budget.expired():
        improved = False
        for step in steps:
            if budget.expired():
                break
            try:
                candidate = apply(best, step, limit, budget.left())
            except ToolError as error:
                errors.append(str(error))
                continue
            ran += 1
            if candidate.depth <= limit and candidate.ands < best.ands:
                best, improved = candidate, True
                if on_improve:
                    on_improve(best, step)
    if not ran and errors and not all("timed out" in e for e in errors):
        raise ToolError(errors[-1])
    return best


def _balanced(cover, inverted):
    """Two-level cover built as trees that join the earliest signals first."""
    def build(builder, leaves):
        terms = [builder.all_([leaves[v] ^ (not value) for v, value in cube]) for cube in cover]
        return builder.any_(terms) ^ inverted
    return build


def critical_depth(graph, limit, size=8, count=200, timeout=None):
    """Rebuild only windows on paths longer than limit, latest-arriving leaves nearest the root.

    Experimental. Keeps a rebuilt window when (depth, total excess over the limit,
    critical gates, ANDs) gets smaller, so ANDs can rise. The result can still be over the limit.
    """
    graph, budget, tried = load(graph), Budget(timeout), set()

    def excess(g):
        return (g.depth, sum(max(0, g.levels[o >> 1] - limit) for o in g.outputs),
                len(critical(g, limit)["critical"]) if g.depth > limit else 0, g.ands)

    for _ in range(count):
        if graph.depth <= limit or budget.expired():
            break
        slack = critical(graph, limit)["slack"]
        late = [v for v in graph.order if slack[v] < 0 and (graph.levels[v], v) not in tried]
        if not late:
            break
        root = min(late, key=lambda v: (slack[v], -graph.levels[v]))
        tried.add((graph.levels[root], root))
        part, stitch = window(graph, root, size)
        n, rows = tables_of(part)
        leaves = sorted(range(n), key=lambda i: graph.levels[part.inputs[i]], reverse=True)
        full = (1 << (1 << n)) - 1
        for candidate in (_balanced(cubes(n, rows[0]), 0), _balanced(cubes(n, rows[0] ^ full), 1),
                          from_bdd(n, rows, leaves), from_sop(n, rows)):
            rebuilt = stitch(candidate)
            if excess(rebuilt) < excess(graph) and check(rebuilt, graph)["equivalent"]:
                graph, tried = rebuilt, set()
                break
    return graph
