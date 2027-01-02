"""Shallow circuits straight from the truth table: select, then two classes.

The inputs are split into three groups. For every setting of the select inputs an output is an OR of products
"the high inputs are one of these settings and the low inputs one of those", and equal products of different
selects are built once. Everything is computed at the same time, so the depth is near the logarithm of the number
of products. The split is searched for the least sum of 2^level over the products, which is what bounds the depth
of their OR. Nothing here knows the function: a small divisor or an exponent is found as the select on its own.
"""

import random
from collections import Counter

# most inputs of the function (more would need many gigabytes), most select inputs, tries for the split of one
# output and of all outputs together (0 tries build nothing)
SETTINGS = {"inputs", "selects", "tries", "joint_tries"}
STARTS, STALL = 3, 30  # searches of one split, and moves without a gain that end one


def _log(count):
    return (count - 1).bit_length() if count > 1 else 0


class Table:
    """One output as a number with a bit for each input value, for any order of the inputs."""

    def __init__(self, table, inputs):
        self.inputs, self.start, self.size = inputs, table, 1 << inputs
        self.masks = {}

    def swap(self, table, p, q):
        """The table after inputs at places p < q change places."""
        if (p, q) not in self.masks:
            def zeros(i):  # the rows where input i is 0
                return ((1 << self.size) - 1) // ((1 << (2 << i)) - 1) * ((1 << (1 << i)) - 1)
            self.masks[p, q] = zeros(q) & zeros(p) << (1 << p), (1 << q) - (1 << p)
        mask, shift = self.masks[p, q]
        change = (table >> shift ^ table) & mask
        return table ^ change ^ change << shift

    def ordered(self, order):
        """Place k of the result is input order[k]."""
        table, now = self.start, list(range(self.inputs))
        for k, want in enumerate(order):
            at = now.index(want)
            if at != k:
                table = self.swap(table, k, at)
                now[k], now[at] = now[at], now[k]
        return table


def _rows(table, inputs, low, high):
    """{rows of one select setting: how many settings have them}. A row holds 2^low bits, as bytes."""
    data = table.to_bytes(1 << inputs - 3, "little")
    size = 1 << low + high - 3
    return Counter(data[i:i + size] for i in range(0, len(data), size))


def _price(table, inputs, low, high):
    """(sum of 2^level of the products, their number) for the output or its inverse, whichever is less"""
    row, count, highs = 1 << low - 3, 1 << low, 1 << high
    select = inputs - low - high
    wide, tall, deep = (1 << _log(k) if k else 0 for k in (low, high, select))
    sums = [[0, 0], [0, 0]]
    for rows, times in _rows(table, inputs, low, high).items():
        base = deep * min(times, (1 << select) - times)
        for data, k in Counter(rows[i:i + row] for i in range(0, len(rows), row)).items():
            ones = int.from_bytes(data, "little").bit_count()
            price = 2 * (base + tall * min(k, highs - k) + wide * min(ones, count - ones))
            for flip, empty in enumerate((0, count)):
                if ones != empty:
                    sums[flip][0] += price
                    sums[flip][1] += 1
    return tuple(min(sums))


def _search(tables, inputs, select, tries, rng):
    """(price, order of the inputs from the low group to the select) for the best split found"""
    rest = inputs - select
    low = max(3, (rest + 1) // 2)
    high, seen = rest - low, {}

    def group(k):
        return 0 if k < low else 1 if k < rest else 2

    def price(order, places):
        key = frozenset(order[:low]), frozenset(order[low:rest])
        if key not in seen:
            found = [_price(t, inputs, low, high) for t in places]
            seen[key] = sum(v for v, _ in found), sum(n for _, n in found)
        return seen[key]
    starts = []
    for at in range(rest + 1 if select else 1):
        starts.append([i for i in range(inputs) if not at <= i < at + select] + list(range(at, at + select)))
    starts += [rng.sample(range(inputs), inputs) for _ in range(STARTS)]
    ranked = sorted((price(order, places), order) for order in starts for places in [[t.ordered(order) for t in tables]])
    best = None
    for value, order in ranked[:STARTS]:
        order, stall, end = list(order), 0, len(seen) + tries // STARTS
        places = [t.ordered(order) for t in tables]
        while stall < STALL and len(seen) < end:
            p, q = sorted(rng.sample(range(inputs), 2))
            if group(p) == group(q):
                continue
            moved = [t.swap(place, p, q) for t, place in zip(tables, places)]
            order[p], order[q] = order[q], order[p]
            new = price(order, moved)
            if new < value:
                value, places, stall = new, moved, 0
            else:
                order[p], order[q] = order[q], order[p]
                stall += 1
        if best is None or (value, order) < best[:2]:
            best = value, order, low, high
    return best


class Synthesis:
    def __init__(self, b):
        self.b, self.functions, self.covers = b, {}, {}

    def cover(self, need, may, inputs):
        """(cubes, what they cover) with need <= cover <= may; a cube is (inputs that are 1, inputs that are 0)."""
        if not need:
            return (), 0
        full = (1 << (1 << inputs)) - 1
        if may == full:
            return ((0, 0),), full
        key = need, may, inputs
        if key not in self.covers:
            half, bit = 1 << inputs - 1, 1 << inputs - 1
            mask = (1 << half) - 1
            need0, need1, may0, may1 = need & mask, need >> half, may & mask, may >> half
            zeros, got0 = self.cover(need0 & ~may1, may0, inputs - 1)
            ones, got1 = self.cover(need1 & ~may0, may1, inputs - 1)
            both, got = self.cover(need0 & ~got0 | need1 & ~got1, may0 & may1, inputs - 1)
            self.covers[key] = (tuple((p, q | bit) for p, q in zeros) + tuple((p | bit, q) for p, q in ones) + both,
                                got0 | got | (got1 | got) << half)
        return self.covers[key]

    def function(self, literals, table):
        """A function of a few inputs as two levels of itself or its inverse, whichever is earlier."""
        b, n = self.b, len(literals)
        full = (1 << (1 << n)) - 1
        if table in (0, full):
            return int(table == full)
        key = tuple(literals), table
        if key not in self.functions:
            ways = []
            for flip in (0, 1):
                cubes, _ = self.cover(table ^ full * flip, table ^ full * flip, n)
                sizes = [(p | q).bit_count() for p, q in cubes]
                ways.append((_log(sum(1 << _log(k) for k in sizes)), sum(sizes), flip, cubes))
            *_, flip, cubes = min(ways)
            self.functions[key] = flip ^ b.any_([
                b.all_([t ^ (q >> i & 1) for i, t in enumerate(literals) if (p | q) >> i & 1]) for p, q in cubes])
        return self.functions[key]

    def output(self, table, order, low, high):
        """The output whose table is given for this order of the inputs."""
        b, inputs, results = self.b, len(order), []
        literals = [b.words[0][i] for i in order]
        groups = literals[:low], literals[low:low + high], literals[low + high:]
        size, row = 1 << low + high - 3, 1 << low - 3
        data = table.to_bytes(1 << inputs - 3, "little")
        selects = {}
        for k in range(1 << inputs - low - high):
            rows = data[k * size:(k + 1) * size]
            selects[rows] = selects.get(rows, 0) | 1 << k
        for flip in (0, 1):
            products, full = {}, (1 << (1 << low)) - 1
            for rows, select in selects.items():
                classes = {}
                for k in range(1 << high):
                    mask = int.from_bytes(rows[k * row:(k + 1) * row], "little") ^ full * flip
                    if mask:
                        classes[mask] = classes.get(mask, 0) | 1 << k
                for pair in classes.items():
                    products[pair] = products.get(pair, 0) | select
            results.append(flip ^ b.any_([
                b.all_([self.function(g, t) for g, t in zip(groups, (mask, highs, select))])
                for (mask, highs), select in products.items()]))
        return min(results, key=b.level)


def starts(values, inputs, outputs, config, builder):
    """Yield one graph with an own split for every output, then one for each number of select inputs with a split
    that all outputs share, which is deeper and smaller."""
    if not 4 <= inputs <= config["inputs"]:
        return
    tables = [Table(int("".join(str(v >> bit & 1) for v in reversed(values)), 2), inputs) for bit in range(outputs)]
    rng, counts = random.Random(0), range(min(config["selects"], inputs - 4) + 1)
    if config["tries"]:
        b = builder()
        synthesis, result = Synthesis(b), []
        for t in tables:
            if t.start in (0, (1 << t.size) - 1):
                result.append(int(t.start > 0))
                continue
            _, order, low, high = min(_search([t], inputs, select, config["tries"], rng) for select in counts)
            result.append(synthesis.output(t.ordered(order), order, low, high))
        b.output(result)
        yield b, {"truth": "flat"}
    for select in counts if config["joint_tries"] else ():
        b = builder()
        synthesis = Synthesis(b)
        _, order, low, high = _search(tables, inputs, select, config["joint_tries"], rng)
        b.output([synthesis.output(t.ordered(order), order, low, high) for t in tables])
        yield b, {"truth": "flat", "selects": order[low + high:]}
