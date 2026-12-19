"""Work on parts of a graph: output cones, output merging and cut windows."""

import random

from aigtools import Aig

from .construct import Gates
from .core import ToolError, load
from .measure import check, score


def cone(graph, outputs):
    """The logic of the chosen outputs only, with the same inputs."""
    graph = load(graph)
    builder = Gates(len(graph.inputs))
    literals = builder.embed(graph)
    builder.output([literals[i] for i in outputs])
    return builder.aig()


def replace_outputs(graph, outputs, part):
    """Graph with output outputs[k] taken from output k of part (same inputs)."""
    graph, part = load(graph), load(part)
    if len(part.outputs) != len(outputs) or len(part.inputs) != len(graph.inputs):
        raise ValueError("part needs the same inputs and one output per replaced output")
    builder = Gates(len(graph.inputs))
    literals = builder.embed(graph)
    for i, literal in zip(outputs, builder.embed(part)):
        literals[i] = literal
    builder.output(literals)
    return builder.aig()


def _cost(graph, literal):
    """(ANDs, depth) of the logic behind one output literal."""
    seen, stack = set(), [literal >> 1]
    while stack:
        node = stack.pop()
        if node in graph.gates and node not in seen:
            seen.add(node)
            stack.extend(lit >> 1 for lit in graph.gates[node])
    return len(seen), graph.levels[literal >> 1]


def merge(graphs, choose=None):
    """Take every output from one of several equivalent graphs and share common logic.

    choose(output, cones) returns the index of the graph to use; cones[k] is the
    single-output graph from graphs[k]. The default takes the fewest ANDs, then the
    least depth, output by output, which ignores sharing between outputs.
    """
    graphs = [load(g) for g in graphs]
    n, m = len(graphs[0].inputs), len(graphs[0].outputs)
    if any((len(g.inputs), len(g.outputs)) != (n, m) for g in graphs):
        raise ValueError("the graphs have different inputs or outputs")
    def pick(i):
        if choose is not None:
            return choose(i, [cone(g, [i]) for g in graphs])
        return min(range(len(graphs)), key=lambda k: _cost(graphs[k], graphs[k].outputs[i]))

    builder = Gates(n)
    copies = [builder.embed(g) for g in graphs]
    builder.output([copies[pick(i)][i] for i in range(m)])
    return builder.aig()


def window(graph, root, size=8):
    """Cut out the logic of gate variable root down to at most size leaves.

    Returns (part, stitch). part has one input per leaf and one output (root).
    stitch(new_part) returns the whole graph with that part replaced. new_part is a
    graph with the same leaves as inputs, or a function f(builder, leaf_literals) ->
    literal that builds inside the whole graph (so builder.all_/any_ balance by the
    leaves' real levels). stitch does not check equivalence: call check().
    """
    graph = load(graph)
    if root not in graph.gates:
        raise ValueError(f"{root} is not a gate variable")
    if not 2 <= size <= 16:
        raise ValueError("size must be 2..16")
    leaves = {lit >> 1 for lit in graph.gates[root]} - {0}
    inside = {root}
    while True:
        choices = [(graph.levels[v], v) for v in leaves if v in graph.gates
                   and len(leaves - {v} | {l >> 1 for l in graph.gates[v]} - inside - {0}) <= size]
        if not choices:
            break
        node = max(choices)[1]
        inside.add(node)
        leaves = leaves - {node} | {l >> 1 for l in graph.gates[node]} - inside - {0}
    leaves = sorted(leaves)
    part = Aig(leaves, [2 * root], {v: graph.gates[v] for v in inside})

    def stitch(replacement):
        builder = Gates(len(graph.inputs))

        def node(copied):
            literals = [copied[v] for v in leaves]
            if callable(replacement):
                return replacement(builder, literals)
            return builder.embed(replacement, literals)[0]

        builder.output(builder.embed(graph, replace={root: node}))
        return builder.aig()

    return part, stitch


def rewrite_windows(graph, optimize, size=8, count=50, seed=0, limit=None, timeout=None):
    """Optimize random windows with optimize(part) -> part and keep every improvement."""
    from .search import Budget

    graph, rng, budget = load(graph), random.Random(seed), Budget(timeout)
    for _ in range(count):
        if budget.expired() or not graph.order:
            break
        part, stitch = window(graph, rng.choice(graph.order), size)
        try:
            candidate = stitch(optimize(part))
        except ToolError:
            continue
        if score(candidate, limit) < score(graph, limit) and check(candidate, graph)["equivalent"]:
            graph = candidate
    return graph
