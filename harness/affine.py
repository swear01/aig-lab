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
    left = range(1, size)
    for x in random.Random(0).sample(range(size), min(size, 16)):
        change = values[0] ^ values[x]
        left = [a for a in left if values[a] ^ values[x ^ a] == change]
        if not left:
            return []

    def reduce(a):
        for b in basis:
            a = min(a, a ^ b)
        return a
    for a in left:
        change = values[0] ^ values[a]
        if reduce(a) == a and all(values[x] ^ values[x ^ a] == change for x in range(size)):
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


def _shuffle(pick, items):
    """Random.shuffle without its calls."""
    bits = pick.getrandbits
    for i in range(len(items) - 1, 0, -1):
        k = (i + 1).bit_length()
        j = bits(k)
        while j > i:
            j = bits(k)
        items[i], items[j] = items[j], items[i]


def _cover(points, directions, pick, rank):
    """Affine subspaces (point, basis) inside points that together contain all of them. directions limits the
    basis, None allows every one."""
    swaps = [sum(1 << y for y in range(1 << rank) if not y >> k & 1) for k in range(rank)]
    everything = sum(1 << y for y in points)
    left, found = set(points), []
    while left:
        best = None
        for start in pick.sample(sorted(left), min(len(left), 6)):
            space, basis = {start}, []
            order = sorted({start ^ q for q in points} - {0}) if directions is None else list(directions)
            _shuffle(pick, order)
            room = everything  # bit y is set if y and its shifts by the directions so far all lie inside points
            for d in order:
                if room >> (start ^ d) & 1 and start ^ d not in space:
                    space |= {q ^ d for q in space}
                    basis.append(d)
                    moved = room
                    for k in range(rank):
                        if d >> k & 1:
                            moved = (moved & swaps[k]) << (1 << k) | moved >> (1 << k) & swaps[k]
                    room &= moved
                    if room.bit_count() == len(space):
                        break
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
    # A pair is one number, and waits in the heap of its count, lower levels first. Pairs of one set are left out.
    shift, low = 24, (1 << 24) - 1
    pairs = Counter(p for s in sets for p in itertools.combinations(sorted(s), 2))
    count, heaps = {a << shift | b: n for (a, b), n in pairs.items() if n > 1}, {}

    def entry(p):
        return max(level(p >> shift), level(p & low)) << 2 * shift | p
    for p, n in count.items():
        heaps.setdefault(n, []).append(entry(p))
    for heap in heaps.values():
        heapq.heapify(heap)
    top = max(heaps, default=1)
    while top > 1:
        heap = heaps.get(top)
        if not heap:
            top -= 1
            continue
        pair = heapq.heappop(heap) & (1 << 2 * shift) - 1
        now = count.get(pair, 0)
        if now != top:  # it changed meanwhile
            if now:
                heapq.heappush(heaps.setdefault(now, []), entry(pair))
                top = max(top, now)
            continue
        a, b = pair >> shift, pair & low
        c = join(a, b)
        known = c in homes
        shared, beside = homes[a] & homes[b], Counter()
        homes[a] -= shared
        homes[b] -= shared
        for i in shared:
            sets[i] -= {a, b}
            beside.update(sets[i])
            sets[i].add(c)
        homes[c] = homes.get(c, set()) | shared
        del count[pair]
        for x, n in beside.items():
            for y in (a, b):
                p = x << shift | y if x < y else y << shift | x
                if p in count:
                    if count[p] - n > 1:
                        count[p] -= n
                    else:
                        del count[p]
            if x == c:
                continue
            if known:
                n = len(homes[x] & homes[c])
            if n > 1:
                p = x << shift | c if x < c else c << shift | x
                if count.get(p) != n:
                    count[p] = n
                    heapq.heappush(heaps.setdefault(n, []), entry(p))
                    top = max(top, n)
    return [tree(s, level, join) for s in sets]


def tree(literals, level, join):
    heap = [(level(x), x) for x in literals]
    heapq.heapify(heap)
    while len(heap) > 1:
        c = join(heapq.heappop(heap)[1], heapq.heappop(heap)[1])
        heapq.heappush(heap, (level(c), c))
    return heap[0][1]


class _TooLarge(Exception):
    pass


def _least_depth(levels):
    """No tree of two-input gates over leaves of these levels is shallower."""
    return (sum(1 << v for v in levels) - 1).bit_length() if levels else 0


def starts(values, inputs, outputs, config, builder, limit, max_ands):
    """Graphs that compute some sums of the inputs first, then ANDs of these, their ORs, and one last sum for
    each output. values packs the output bits for each input. builder makes an empty Builder.
    limit(depth) is the most ANDs worth having at that depth. A try is given up once it must end above it."""
    if not config["tries"]:
        return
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
    for i in range(outputs):
        # Output i is a sum of inputs + g(y). A form of y moves between the two, so the best is one with few ones in g.
        linear = sum(1 << p for p, v in basis.items() if (values[0] ^ values[v]) >> i & 1)
        g = [values[p] >> i & 1 for p in points]
        far = _walsh(g)
        options = [(min(n, len(g) - n), (linear ^ masks[w]).bit_count(), w, int(2 * n > len(g))) for w, n in enumerate(far)]
        least = min(options)[0]
        options = sorted(o for o in options if o[0] == least)[:4]
        parts.append((linear, g, options))
    weights = [mask.bit_count() for mask in masks]
    # The lightest sums that tell all points y apart, and the change of y that turns over only one of them.
    axes, span = [], {0}
    for u in sorted(range(1, 1 << rank), key=lambda u: (masks[u].bit_count(), u)):
        if u not in span:
            axes.append(u)
            span |= {s ^ u for s in span}
    axes_light = sorted(axes, key=lambda u: (weights[u], u))
    turns = [next(d for d in range(1 << rank) if all(_parity(d & v) == (u == v) for v in axes)) for u in axes]
    light = sorted(range(1, 1 << rank), key=lambda u: (weights[u], u))
    heavy = [2 * (w - 1).bit_length() for w in weights]  # the least level of each sum
    even = {}  # direction: bit u is set if the form u does not change along it

    for t in range(config["tries"]):
        pick = random.Random(t)
        # Terms over any sums, products of the fixed sums, or one product for each point, which outputs can share.
        kind = t % 3
        used, terms, users, ends = Counter(), [], [], []
        rank_key = [2 * w + 1 for w in weights]  # by weight, then sums that other terms need already
        products, depth = set(), 0
        for linear, g, options in parts:
            _, _, w, flip = options[0] if t // 3 % 2 == 0 else pick.choice(options)
            on = {y for y, bit in enumerate(g) if bit ^ flip ^ _parity(y & w)}
            mine = []
            for start, directions in _cover(on, (None, turns, [])[kind], pick, rank):
                normal = -1
                for d in directions:
                    if d not in even:
                        even[d] = sum(1 << u for u in range(1 << rank) if not _parity(u & d))
                    normal &= even[d]
                normal = [u for u in (axes_light if kind else light) if normal >> u & 1]
                if t // 6 % 2:  # sums that other terms need already come first
                    normal = [u for u in normal if used[u]] + [u for u in normal if not used[u]]
                else:
                    normal.sort(key=rank_key.__getitem__)
                chosen, span = [], {0}
                for u in normal:
                    if u not in span:
                        chosen.append(u)
                        if len(chosen) == rank - len(directions):
                            break
                        span |= {s ^ u for s in span}
                used.update(chosen)
                for u in chosen:
                    rank_key[u] = 2 * weights[u]
                mine.append(len(terms))
                terms.append([(u, _parity(u & start)) for u in chosen])
            users.append(mine)
            ends.append((linear ^ masks[w], flip))
            # Different products of two or more sums are different gates, and so are sums of two or more inputs.
            large = [terms[k] for k in mine if len(terms[k]) > 1]
            products.update(frozenset(term) for term in large)
            levels = [_least_depth([heavy[u] for u, _ in term]) for term in large]
            depth = max(depth, _least_depth(levels) + (2 if large and ends[-1][0] else 0))
            most = min(max_ands, limit(depth))
            least = len(products) + sum(weights[u] > 1 for u in used)
            if least > most:
                break
        if least > most:
            continue
        b = builder()
        x = b.words[0]

        def counted(gate):
            def join(p, q):
                if len(b._gates) > most:
                    raise _TooLarge
                return gate(p, q)
            return join

        # The sums share parts, or each is as shallow as possible.
        wanted = sorted({masks[u] for u in used} | {mask for mask, _ in ends} - {0})
        bits = [[x[j] for j in range(inputs) if mask >> j & 1] for mask in wanted]
        try:
            if t // 12 % 2:
                sums = [tree(s, b.level, counted(b.xor)) for s in bits]
            else:
                sums = _joined(bits, b.level, counted(b.xor))
            sums = {0: 0} | dict(zip(wanted, sums))
            found = [[sums[masks[u]] ^ 1 ^ v for u, v in term] or [1] for term in terms]
            found = _joined(found, b.level, counted(b.and_))
            residuals = _joined([[found[k] for k in mine] or [0] for mine in users], b.level, counted(b.or_))
        except _TooLarge:
            continue
        for value, (mask, flip) in zip(residuals, ends):
            b.output(b.xor(value, sums[mask]) ^ flip)
        if len(b._gates) > max_ands:
            continue
        graph = b.aig()
        if graph.ands <= limit(graph.depth):
            yield graph, {"truth": "affine", "try": t}

        # A single product can drop a test: L XOR (P AND Q) selects
        # L XOR Q or L with P. Compute the cheaper prediction directly
        # from the inputs, in parallel with the remaining tests.
        changed = False
        for i, (mine, (mask, flip)) in enumerate(zip(users, ends)):
            if not mask or len(mine) != 1 or len(terms[mine[0]]) < 2:
                continue
            row = terms[mine[0]]
            q, bit = min(row, key=lambda test: ((mask ^ masks[test[0]]).bit_count(), test))
            pred = mask ^ masks[q]
            value = b.parity(x[j] for j in range(inputs) if pred >> j & 1) ^ 1 ^ bit
            control = b.all_(sums[masks[u]] ^ 1 ^ v for u, v in row if u != q)
            b.outputs[i] = b.mux(control, value, sums[mask]) ^ flip
            changed = True
        if changed and len(b._gates) <= max_ands:
            # The first graph and the mux graph share a builder, so now
            # count just the nodes reachable from the new output literals.
            graph = b.aig()
            if graph.ands <= limit(graph.depth):
                yield graph, {"truth": "affine", "try": t, "select": "prediction"}
