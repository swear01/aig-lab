"""Circuits from a split of the inputs into two groups.

Settings of one group that give the same outputs whatever the other group does belong to one class, so only the
classes matter. The split is searched for few classes, which finds the inputs that belong together. Every output is
then an OR of products: "the left class is one of these and the right class one of those". The sides of a product
are functions of one group and are built the same way from smaller groups.
"""

import random

# tries for the search of a split, how many splits are built, the most class pairs of a split that is built, the
# largest part they may be of all input values (a split that merges nearly nothing only builds the truth table), the
# prices of a level when a split is built from products, and how many times the ANDs of the smallest start a graph
# may have
SETTINGS = {"tries", "splits", "cells", "share", "powers", "size"}


def _classes(rows):
    """(class of each row, one row of each class)"""
    seen = {}
    return [seen.setdefault(row, len(seen)) for row in rows], list(seen)


def _spots(positions):
    """The input value of every setting of these bits."""
    spots = [0]
    for p in positions:
        spots += [s | 1 << p for s in spots]
    return spots


def _table(values, left, right):
    """The distinct rows of the outputs, and the class of each left and right setting."""
    shift = _spots(right)
    row_class, rows = _classes([tuple(values[s | t] for t in shift) for s in _spots(left)])
    column_class, columns = _classes(list(zip(*rows)))
    return row_class, column_class, list(zip(*columns))


def _ordered(classes, rows):
    """Number the classes by the sum of their outputs. Classes that stand for numbers then follow their order."""
    order = sorted(range(len(rows)), key=lambda i: (sum(rows[i]), rows[i]))
    place = {c: i for i, c in enumerate(order)}
    return [place[c] for c in classes], [rows[i] for i in order]


def splits(values, inputs, tries, seed):
    """The best split found for each size of the left group, best first, as (classes left x right, left, right)."""
    pick, best, known = random.Random(seed), {}, {}

    def cost(left):
        key = frozenset(left)
        if key not in known:
            right = [i for i in range(inputs) if i not in key]
            _, _, rows = _table(values, sorted(key), right)
            known[key] = len(rows) * len(rows[0]), sorted(key), right
        return known[key]
    for size in range(max(1, inputs // 2 - 1), inputs // 2 + 1):
        starts = [range(size), range(inputs - size, inputs), range(0, 2 * size, 2)]
        found = min(map(cost, starts))
        for _ in range(tries):
            left, right = list(found[1]), list(found[2])
            for _ in range(pick.choice((1, 1, 2))):
                i, j = pick.randrange(size), pick.randrange(inputs - size)
                left[i], right[j] = right[j], left[i]
            found = min(found, cost(left))
        best[size] = found
    return sorted(best.values())


class Synthesis:
    """Builds functions of a few literals with b. power is what one more level costs a product: 1 doubles its
    price, which counts leaves of a balanced tree, and 0 only counts products."""

    def __init__(self, b, power, tries, seed):
        self.b, self.power, self.tries, self.pick, self.known = b, power, tries, random.Random(seed), {}

    def function(self, bits, table):
        """The literal of a function of these literals: bit i of table is its value at setting i."""
        size = 1 << len(bits)
        full = (1 << size) - 1
        if table in (0, full):
            return int(table > 0)
        flip = table & 1  # a function and its complement are one gate
        key = tuple(bits), table ^ full * flip
        if key not in self.known:
            self.known[key] = self._new(list(bits), key[1], size)
        return self.known[key] ^ flip

    def _new(self, bits, table, size):
        for i in range(len(bits)):  # drop the inputs that do not matter
            low = (1 << size) // ((1 << (2 << i)) - 1) * ((1 << (1 << i)) - 1)
            if table & low == table >> (1 << i) & low:
                rest = [s for s in range(size) if not s >> i & 1]
                return self.function(bits[:i] + bits[i + 1:], sum((table >> s & 1) << k for k, s in enumerate(rest)))
        if len(bits) == 1:
            return bits[0] ^ (table == 1)
        values, best = [table >> s & 1 for s in range(size)], None
        for left, right in self._halves(sorted(range(len(bits)), key=lambda i: self.b.level(bits[i]))):
            rows, columns, matrix = _table(values, left, right)
            now = len(matrix) * len(matrix[0]), left, right, rows, columns, matrix
            best = now if best is None or now[0] < best[0] else best
        _, left, right, rows, columns, matrix = best
        return self.output([bits[i] for i in left], [bits[i] for i in right], rows, columns, matrix, 0, 1)

    def _halves(self, order):
        half = len(order) // 2
        for k in range(len(order)):
            turned = order[k:] + order[:k]
            yield turned[:half], turned[half:]
        if len(order) >= 4:
            yield order[::2], order[1::2]

    def output(self, left, right, rows, columns, matrix, bit, tries=None):
        """The OR of products for one bit of the matrix, or its complement if that is better."""
        b, best = self.b, None
        side = [sum(1 << i for i, c in enumerate(rows) if c == k) for k in range(len(matrix))]
        other = [sum(1 << i for i, c in enumerate(columns) if c == k) for k in range(len(matrix[0]))]

        def product(x, y):
            s = self.function(left, sum(t for k, t in enumerate(side) if x >> k & 1))
            t = self.function(right, sum(t for k, t in enumerate(other) if y >> k & 1))
            return s, t

        def price(x, y):
            s, t = product(x, y)
            return 2 ** (self.power * (max(b.level(s), b.level(t)) + (s != 1 and t != 1)))
        prices = {}
        for flip in (0, 1):
            table = [sum((v >> bit & 1 ^ flip) << j for j, v in enumerate(row)) for row in matrix]
            for k in range(tries or self.tries):
                chosen = self._cover(table, price, prices, 0.5 * (k > 0))
                cost = sum(prices[q] for q in chosen)
                if best is None or cost < best[0]:
                    best = cost, chosen, flip
        return b.any_(b.and_(*product(x, y)) for x, y in best[1]) ^ best[2]

    def _cover(self, table, price, prices, noise):
        """Rectangles (set of rows, set of columns) of ones that contain every one of the table."""
        left, chosen = list(table), []

        def score(x, y):
            if (x, y) not in prices:
                prices[x, y] = price(x, y)
            gain = sum((left[k] & y).bit_count() for k in range(len(table)) if x >> k & 1)
            return gain / prices[x, y] * (1 + noise * self.pick.random())
        while any(left):
            open_rows = [i for i, row in enumerate(left) if row]
            seeds = sorted(open_rows, key=lambda i: -left[i].bit_count())[:2] + self.pick.sample(open_rows, min(2, len(open_rows)))
            best = None
            for i in dict.fromkeys(seeds):
                y = table[i]
                while True:
                    x = sum(1 << k for k, row in enumerate(table) if row & y == y)
                    now = score(x, y), x, y
                    best = now if best is None or now > best else best
                    # Give up some columns so that one more row fits: the row that keeps most new ones.
                    options = {y & row for k, row in enumerate(table) if left[k] and row & y != y} - {0}
                    if not options:
                        break
                    y = max(options, key=lambda y: (sum((left[k] & y).bit_count() for k, row in enumerate(table) if row & y == y), y))
            _, x, y = best
            chosen.append((x, y))
            left = [row & ~y if x >> k & 1 else row for k, row in enumerate(left)]
        for i in reversed(range(len(chosen))):  # drop what the others contain
            x, y = chosen[i]
            others = [0] * len(table)
            for j, (u, v) in enumerate(chosen):
                if j != i:
                    others = [row | v if u >> k & 1 else row for k, row in enumerate(others)]
            if all(not y & ~row for k, row in enumerate(others) if x >> k & 1):
                chosen.pop(i)
        return chosen


def _gates(b, literals):
    """The number of ANDs below these literals."""
    seen, stack = set(), [t >> 1 for t in literals]
    while stack:
        v = stack.pop()
        if v in b._gates and v not in seen:
            seen.add(v)
            stack += [t >> 1 for t in b._gates[v]]
    return len(seen)


def starts(values, inputs, outputs, config, builder, planes, limit):
    """Yield graphs for the best splits. planes maps a name to a function that builds the outputs from one wire for
    each class of a group. The first split is also built from products.
    A split is given up when its graph has more than limit ANDs."""
    if not config["splits"]:
        return
    found = splits(values, inputs, config["tries"], 0)[:config["splits"]]
    for k, (cells, left, right) in enumerate(found):
        if cells > min(config["cells"], config["share"] * len(values)):
            continue
        rows, columns, matrix = _table(values, left, right)
        rows, matrix = _ordered(rows, matrix)
        columns, turned = _ordered(columns, list(zip(*matrix)))
        matrix = list(zip(*turned))

        def begin(power):
            b = builder()
            return b, Synthesis(b, power, 1, 0), [b.words[0][i] for i in left], [b.words[0][i] for i in right]
        for name, plane in planes.items():
            b, synthesis, mine, other = begin(1)
            sides = (mine, rows, len(matrix)), (other, columns, len(matrix[0]))
            wires = [[synthesis.function(bits, sum(1 << i for i, c in enumerate(group) if c == k)) for k in range(count)]
                     for bits, group, count in sides]

            def least(side, k):
                """1 when the class of this side is k or a later one."""
                bits, group, _ = sides[side]
                return synthesis.function(bits, sum(1 << i for i, c in enumerate(group) if c >= k))
            b.output(plane(b, wires, least, lambda index: matrix[index[0]][index[1]], outputs))
            if _gates(b, b.outputs) > limit:
                break  # the other ways to build it are not that much smaller
            yield b.aig(), {"truth": "classes", "left": left, **dict(name)}
        for power in config["powers"] if k == 0 else ():
            b, synthesis, mine, other = begin(power)
            for bit in range(outputs):
                b.output(synthesis.output(mine, other, rows, columns, matrix, bit))
                if _gates(b, b.outputs) > limit:
                    break
            else:
                yield b.aig(), {"truth": "products", "left": left, "power": power}
