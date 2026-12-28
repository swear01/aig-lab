"""Circuits for functions that become small after a change of the linear coordinates, such as decoders of codes."""

from collections import Counter
import heapq
import itertools
import random

# The most coordinates that may stay nonlinear and how many random choices are tried.
SETTINGS = {"rank", "tries"}


def structures(values, inputs):
    """A basis of the a for which values[x] ^ values[x ^ a] is the same for every x, reduced and sorted."""
    size, basis = 1 << inputs, []
    probes = random.Random(0).sample(range(size), min(size, 16))

    def reduce(a):
        for b in basis:
            a = min(a, a ^ b)
        return a
    for a in range(1, size):
        change = values[0] ^ values[a]
        if all(values[x] ^ values[x ^ a] == change for x in probes) and reduce(a) == a:
            if all(values[x] ^ values[x ^ a] == change for x in range(size)):
                basis = sorted([min(b, b ^ a) if b >> a.bit_length() - 1 & 1 else b for b in basis] + [a], reverse=True)
    return basis


def _parity(x):
    return x.bit_count() & 1


def _echelon(vectors):
    """{pivot bit: vector} with every pivot in one vector only."""
    rows = {}
    for v in vectors:
        for p, r in rows.items():
            if v >> p & 1:
                v ^= r
        if v:
            q = v.bit_length() - 1
            for p in rows:
                if rows[p] >> q & 1:
                    rows[p] ^= v
            rows[q] = v
    return rows


def _walsh(bits):
    """For every linear form w the number of points where bits differ from it."""
    t = [1 - 2 * b for b in bits]
    step = 1
    while step < len(t):
        for i in range(0, len(t), 2 * step):
            for j in range(i, i + step):
                t[j], t[j + step] = t[j] + t[j + step], t[j] - t[j + step]
        step *= 2
    return [(len(t) - v) // 2 for v in t]


def _cover(points, directions, pick):
    """Affine subspaces (point, basis) inside points that together contain all of them. directions limits the
    basis, None allows every one."""
    left, found = set(points), []
    while left:
        best = None
        for start in pick.sample(sorted(left), min(len(left), 6)):
            space, basis = {start}, []
            order = sorted({start ^ q for q in points} - {0}) if directions is None else list(directions)
            pick.shuffle(order)
            for d in order:
                if start ^ d not in space and all(q ^ d in points for q in space):
                    space |= {q ^ d for q in space}
                    basis.append(d)
            gain = len(space & left)
            if best is None or gain > best[0]:
                best = gain, start, basis, space
        found.append(best[1:3])
        left -= best[3]
    return found


def _joined(sets, level, join):
    """Combine every set of literals with join, first the pairs that most sets share. One value for each set."""
    sets, homes = [set(s) for s in sets], {}
    for i, s in enumerate(sets):
        for x in s:
            homes.setdefault(x, set()).add(i)
    count = Counter(p for s in sets for p in itertools.combinations(sorted(s), 2))

    def entry(pair):
        return -count[pair], max(map(level, pair)), pair
    heap = [entry(p) for p, n in count.items() if n > 1]
    heapq.heapify(heap)
    while heap:
        old = heapq.heappop(heap)
        a, b = pair = old[2]
        if -old[0] != count[pair]:  # it shrank meanwhile
            if count[pair] > 1:
                heapq.heappush(heap, entry(pair))
            continue
        c, fresh = join(a, b), set()
        for i in sorted(homes[a] & homes[b]):
            s = sets[i]
            for x in s - {a, b}:
                for y in (a, b):
                    count[min(x, y), max(x, y)] -= 1
                if x != c and c not in s:
                    p = min(x, c), max(x, c)
                    count[p] += 1
                    fresh.add(p)
            count[pair] -= 1
            sets[i] = s - {a, b} | {c}
            homes[a].discard(i)
            homes[b].discard(i)
            homes.setdefault(c, set()).add(i)
        for p in fresh:
            if count[p] > 1:
                heapq.heappush(heap, entry(p))
    return [tree(s, level, join) for s in sets]


def tree(literals, level, join):
    heap = [(level(x), x) for x in literals]
    heapq.heapify(heap)
    while len(heap) > 1:
        c = join(heapq.heappop(heap)[1], heapq.heappop(heap)[1])
        heapq.heappush(heap, (level(c), c))
    return heap[0][1]


def starts(rows, inputs, config, builder):
    """Graphs that compute some sums of the inputs first, then ANDs of these, their ORs, and one last sum for
    each output. rows holds the bytes 0 and 1 of each output, input zero first. builder makes an empty Builder."""
    size = 1 << inputs
    values = [0] * size
    for i, row in enumerate(rows):
        for x, bit in enumerate(row):
            values[x] |= (bit & 1) << i
    basis = _echelon(structures(values, inputs))
    free = [j for j in range(inputs) if j not in basis]
    rank = len(free)
    if not basis or rank > config["rank"]:
        return
    # x = a sum of basis vectors for its pivot bits + a point on the free bits: that point is y = Lx.
    forms = [1 << j | sum(1 << p for p, v in basis.items() if v >> j & 1) for j in free]
    masks = [0] * (1 << rank)
    for w in range(1, 1 << rank):
        masks[w] = masks[w & w - 1] ^ forms[(w & -w).bit_length() - 1]
    points = [sum((y >> k & 1) << j for k, j in enumerate(free)) for y in range(1 << rank)]
    parts = []
    for i in range(len(rows)):
        # Output i is a sum of inputs + g(y). A form of y moves between the two, so the best is one with few ones in g.
        linear = sum(1 << p for p, v in basis.items() if (values[0] ^ values[v]) >> i & 1)
        g = [values[p] >> i & 1 for p in points]
        far = _walsh(g)
        options = [(min(n, len(g) - n), (linear ^ masks[w]).bit_count(), w, int(2 * n > len(g))) for w, n in enumerate(far)]
        least = min(options)[0]
        options = sorted(o for o in options if o[0] == least)[:4]
        parts.append((linear, g, options))
    # The lightest sums that tell all points y apart, and the change of y that turns over only one of them.
    axes, span = [], {0}
    for u in sorted(range(1, 1 << rank), key=lambda u: (masks[u].bit_count(), u)):
        if u not in span:
            axes.append(u)
            span |= {s ^ u for s in span}
    turns = [next(d for d in range(1 << rank) if all(_parity(d & v) == (u == v) for v in axes)) for u in axes]
    for t in range(config["tries"]):
        pick = random.Random(t)
        # Terms over any sums, products of the fixed sums, or one product for each point, which outputs can share.
        kind = t % 3
        used, terms, users, ends = Counter(), [], [], []
        for linear, g, options in parts:
            _, _, w, flip = options[0] if t // 3 % 2 == 0 else pick.choice(options)
            on = {y for y, bit in enumerate(g) if bit ^ flip ^ _parity(y & w)}
            mine = []
            for start, directions in _cover(on, (None, turns, [])[kind], pick):
                normal = [u for u in (axes if kind else range(1, 1 << rank)) if not any(_parity(u & d) for d in directions)]
                if t // 6 % 2:  # sums that other terms need already come first
                    normal.sort(key=lambda u: (used[u] == 0, masks[u].bit_count(), u))
                else:
                    normal.sort(key=lambda u: (masks[u].bit_count(), used[u] == 0, u))
                chosen, span = [], {0}
                for u in normal:
                    if u not in span:
                        chosen.append(u)
                        span |= {s ^ u for s in span}
                used.update(chosen)
                mine.append(len(terms))
                terms.append([(u, _parity(u & start)) for u in chosen])
            users.append(mine)
            ends.append((linear ^ masks[w], flip))
        b = builder()
        x = b.words[0]

        # The sums share parts, or each is as shallow as possible.
        wanted = sorted({masks[u] for u in used} | {mask for mask, _ in ends} - {0})
        bits = [[x[j] for j in range(inputs) if mask >> j & 1] for mask in wanted]
        if t // 12 % 2:
            sums = [tree(s, b.level, b.xor) for s in bits]
        else:
            sums = _joined(bits, b.level, b.xor)
        sums = {0: 0} | dict(zip(wanted, sums))
        found = _joined([[sums[masks[u]] ^ 1 ^ v for u, v in term] or [1] for term in terms], b.level, b.and_)
        values = _joined([[found[k] for k in mine] or [0] for mine in users], b.level, b.or_)
        for value, (mask, flip) in zip(values, ends):
            b.output(b.xor(value, sums[mask]) ^ flip)
        yield b.aig(), {"truth": "affine", "try": t}
