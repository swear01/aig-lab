"""Factor equivariant truth tables through rotation classes of a subset of the inputs."""

import itertools

SETTINGS = {"cells", "shared_cells"}


def rotate(x, n, shift):
    return x >> shift | (x & ((1 << shift) - 1)) << (n - shift)


def _settings(indices):
    words = [0]
    for i in indices:
        words += [w | (1 << i) for w in words]
    return words


def _decode(b, indices, words):
    return [b.all_(b.words[0][i] ^ 1 ^ (w >> i & 1) for i in indices) for w in words]


def _build(b, plane, values, n, step, lane, reps, chosen):
    """Choose a representative using just lane. Rotate the complementary word by the same
    amount, look up the answer and rotate it back. Resolve ties once, *before* moving data."""
    shifts = range(0, n, step)
    rest = sorted(set(range(n)) - set(lane))
    first, other = _settings(lane), _settings(rest)
    decoded = _decode(b, lane, first)
    enable = [b.any_(lit for lit, (_, k) in zip(decoded, chosen) if k == shift) for shift in shifts]
    ids = [b.any_(lit for lit, (r, _) in zip(decoded, chosen) if r == rep) for rep in reps]
    bank = dict(zip(other, _decode(b, rest, other)))
    aligned = [b.any_(b.and_(e, bank[rotate(w, n, n - k)]) for e, k in zip(enable, shifts)) for w in other]
    answer = plane(b, [ids, aligned], None, lambda ij: values[reps[ij[0]] | other[ij[1]]], n)
    b.output([b.any_(b.and_(e, answer[(i - k) % n]) for e, k in zip(enable, shifts)) for i in range(n)])
    return b


def starts(values, n, outputs, config, builder, planes, max_ands):
    if n != outputs or not config["cells"]:
        return
    valid = []
    for step in range(1, n):
        if n % step or not all(values[rotate(x, n, step)] == rotate(v, n, step) for x, v in enumerate(values)):
            continue
        valid.append(step)
        if step == 1:
            continue
        # A union of complete cycles is closed under the subgroup. Lanes differing
        # by an equivariant rotation have identical costs, so take one per class.
        for group in itertools.combinations(range(step), step // 2):
            if any(tuple(sorted((i + k) % step for i in group)) < group
                   for k in valid if k < step):
                continue
            lane = [i for i in range(n) if i % step in group]
            chosen = [min((rotate(w, n, k), k) for k in range(0, n, step)) for w in _settings(lane)]
            reps = sorted({r for r, _ in chosen})
            cells = len(reps) << (n - len(lane))
            if cells > config["cells"]:
                continue
            for name, plane in planes.items():
                if dict(name)["plane"] == "thresholds":
                    continue
                if dict(name)["plane"] == "shared" and cells > config["shared_cells"]:
                    continue
                b = _build(builder(), plane, values, n, step, lane, reps, chosen)
                if len(b._gates) <= max_ands:
                    yield b.aig(), {"truth": "symmetry", "step": step, "lane": lane, **dict(name)}
