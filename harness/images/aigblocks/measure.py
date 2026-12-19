"""Measure graphs and compare them on every input."""

from .core import load


def score(graph, limit=None):
    """Sort key: levels over the limit first, then ANDs. Smaller is better."""
    graph = load(graph)
    return (0 if limit is None else max(0, graph.depth - limit), graph.ands)


def stats(graph):
    """ANDs, depth and, per output, its depth and the inputs it depends on."""
    graph = load(graph)
    support = {0: 0, **{var: 1 << i for i, var in enumerate(graph.inputs)}}
    for node in graph.order:
        a, b = graph.gates[node]
        support[node] = support[a >> 1] | support[b >> 1]
    return dict(inputs=len(graph.inputs), outputs=len(graph.outputs), ands=graph.ands, depth=graph.depth,
                output_depths=[graph.levels[out >> 1] for out in graph.outputs],
                output_supports=[[i for i in range(len(graph.inputs)) if support[out >> 1] >> i & 1]
                                 for out in graph.outputs])


def check(graph, ref="task", task="/task"):
    """Compare every input with the task function, or with another graph given as ref."""
    graph = load(graph)
    if isinstance(ref, str) and ref == "task":
        return graph.check(task)
    other = load(ref)
    n = len(graph.inputs)
    if (n, len(graph.outputs)) != (len(other.inputs), len(other.outputs)):
        raise ValueError("the graphs have different inputs or outputs")
    diff = 0
    for a, b in zip(graph.simulate(0, 1 << n), other.simulate(0, 1 << n)):
        diff |= (a ^ b) & ((1 << (1 << n)) - 1)
    return dict(equivalent=not diff, counterexample=(diff & -diff).bit_length() - 1 if diff else None,
                ands=graph.ands, depth=graph.depth)


def critical(graph, limit=None):
    """Slack of every gate against limit (default: the current depth).

    Returns dict(limit, slack={var: levels to spare}, critical=[vars with no slack]).
    Negative slack means the gate is on a path longer than the limit.
    """
    graph = load(graph)
    limit = graph.depth if limit is None else limit
    required = {}
    for out in graph.outputs:
        required[out >> 1] = limit
    for node in reversed(graph.order):
        for lit in graph.gates[node]:
            required[lit >> 1] = min(required.get(lit >> 1, limit), required.get(node, limit) - 1)
    slack = {node: required.get(node, limit) - graph.levels[node] for node in graph.order}
    return dict(limit=limit, slack=slack, critical=[node for node in graph.order if slack[node] <= 0])
