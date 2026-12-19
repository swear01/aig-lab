"""Generate AIGs for word-level blocks with a shared, structurally hashed builder.

A word is a list of literals, least significant bit first. Builder(8, 8) makes
two 8-bit input words; input bits are numbered in that order, so the first
field is in the low bits of the packed input, as in /task. Components return
words or literals that other components take as operands. Identical AND nodes
are built once and constants are folded away.

    from aigwords import Builder
    b = Builder(8, 8)
    x, y = b.words
    total, carry = b.add(x, y, arch="brent_kung")
    b.output(total, carry)       # output bits, in order
    g = b.aig()                  # an aigtools.Aig
    print(g.ands, g.depth)
    g.write("/work/sum.aig")

From a shell, one component per call:

    python3 -m aigwords add /work/add.aig --widths 8,8 --arch kogge_stone
    python3 -m aigwords mul /work/mul.aig --widths 6,6 --arch dadda --signed

It prints one JSON line with the ANDs and depth. python3 -m aigwords -h lists
the operations.

Adder architectures (arch or adder): ripple is the smallest and deepest;
brent_kung, sklansky and kogge_stone are parallel-prefix adders, usually
shallower and larger, more so as the width grows.
"""

import argparse
import json
import sys

import aigtools

ADDERS = ("ripple", "brent_kung", "sklansky", "kogge_stone")
MULTIPLIERS = ("array", "wallace", "dadda")
COMPARATORS = ("ripple", "tree")
COUNTERS = ("compress", "tree")
FILLS = ("zero", "sign", "rotate")
# The AIGER format bounds that aigtools and the verifier accept.
MAX_INPUTS, MAX_OUTPUTS, MAX_ANDS = 16, 256, 100000


def _choice(value, allowed, name):
    if value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}, not {value!r}")


def _same(a, b):
    if len(a) != len(b) or not a:
        raise ValueError(f"words must have the same non-zero width: {len(a)} and {len(b)}")


class Builder:
    """An AIG under construction. Literal 0 is false, 1 is true, x ^ 1 inverts x."""

    def __init__(self, *widths):
        if not widths or any(width < 1 for width in widths):
            raise ValueError("give the positive width of every input word")
        self.words, total = [], 0
        for width in widths:
            self.words.append([2 * (total + i + 1) for i in range(width)])
            total += width
        self.inputs = total
        self.outputs = []
        self._gates = {}
        self._table = {}
        self._levels = [0] * (total + 1)

    # Bits

    def and_(self, a, b):
        if a > b:
            a, b = b, a
        if a == 0 or a == b ^ 1:
            return 0
        if a == 1 or a == b:
            return b
        lit = self._table.get((a, b))
        if lit is None:
            var = len(self._levels)
            self._levels.append(1 + max(self.level(a), self.level(b)))
            self._gates[var] = (a, b)
            lit = self._table[a, b] = 2 * var
        return lit

    def level(self, lit):
        """Depth of a literal."""
        return self._levels[lit >> 1]

    def not_(self, a):
        return a ^ 1

    def or_(self, a, b):
        return self.and_(a ^ 1, b ^ 1) ^ 1

    def xor(self, a, b):
        return self.and_(self.and_(a, b) ^ 1, self.and_(a ^ 1, b ^ 1) ^ 1)

    def mux(self, select, then, other):
        """then when select is 1, else other."""
        if then == other:
            return then
        return self.or_(self.and_(select, then), self.and_(select ^ 1, other))

    def _tree(self, bits, gate, empty):
        """Combine bits pairwise, shallowest first, which gives the least depth."""
        pending = list(bits) or [empty]
        while len(pending) > 1:
            pending.sort(key=self.level, reverse=True)
            pending.append(gate(pending.pop(), pending.pop()))
        return pending[0]

    def all_(self, bits):
        return self._tree(bits, self.and_, 1)

    def any_(self, bits):
        return self._tree(bits, self.or_, 0)

    def parity(self, bits):
        return self._tree(bits, self.xor, 0)

    # Words

    def constant(self, value, width):
        return [(value >> i) & 1 for i in range(width)]

    def extend(self, a, width, signed=False):
        """Zero- or sign-extend, or truncate, a to width bits."""
        return (list(a) + [a[-1] if signed else 0] * width)[:width]

    def invert(self, a):
        return [bit ^ 1 for bit in a]

    def mux_word(self, select, then, other):
        _same(then, other)
        return [self.mux(select, t, o) for t, o in zip(then, other)]

    # Adders and subtractors

    def add(self, a, b, carry_in=0, arch="ripple"):
        """Return (sum, carry_out) of two words of equal width."""
        _same(a, b)
        _choice(arch, ADDERS, "adder")
        n = len(a)
        if arch == "ripple":
            carry, total = carry_in, []
            for x, y in zip(a, b):
                half = self.xor(x, y)
                total.append(self.xor(half, carry))
                carry = self.or_(self.and_(x, y), self.and_(half, carry))
            return total, carry
        half = [self.xor(x, y) for x, y in zip(a, b)]
        gen = [self.and_(x, y) for x, y in zip(a, b)]
        gen[0] = self.or_(gen[0], self.and_(half[0], carry_in))
        prop = list(half)

        def join(high, low):
            gen[high] = self.or_(gen[high], self.and_(prop[high], gen[low]))
            prop[high] = self.and_(prop[high], prop[low])

        steps = [1 << k for k in range(n.bit_length()) if 1 << k < n]
        if arch == "kogge_stone":
            for d in steps:
                for i in range(n - 1, d - 1, -1):
                    join(i, i - d)
        elif arch == "sklansky":
            for d in steps:
                for i in range(n):
                    if i & d:
                        join(i, (i // d) * d - 1)
        else:  # brent_kung
            for d in steps:
                for i in range(2 * d - 1, n, 2 * d):
                    join(i, i - d)
            for d in reversed(steps):
                for i in range(3 * d - 1, n, 2 * d):
                    join(i, i - d)
        carries = [carry_in, *gen]
        return [self.xor(h, c) for h, c in zip(half, carries)], carries[n]

    def sub(self, a, b, arch="ripple"):
        """Return (a - b modulo 2^width, borrow). borrow is 1 when a < b unsigned."""
        total, carry = self.add(a, self.invert(b), 1, arch)
        return total, carry ^ 1

    def negate_if(self, a, condition, arch="ripple"):
        """Two's complement of a when condition is 1, else a."""
        flipped = [self.xor(bit, condition) for bit in a]
        return self.add(flipped, self.constant(0, len(a)), condition, arch)[0]

    def abs_(self, a, arch="ripple"):
        """Magnitude of a signed word, same width (the most negative value reads as unsigned)."""
        return self.negate_if(a, a[-1], arch)

    def absdiff(self, a, b, signed=False, arch="ripple"):
        """|a - b| in the width of the operands."""
        _same(a, b)
        width = len(a) + 1
        diff = self.sub(self.extend(a, width, signed), self.extend(b, width, signed), arch)[0]
        return self.negate_if(diff, diff[-1], arch)[:-1]

    def add_many(self, words, width, arch="dadda", adder="ripple", signed=False):
        """Sum words modulo 2^width. array adds them one by one with adder; wallace and
        dadda reduce the bit columns with full and half adders, then use adder once."""
        _choice(arch, MULTIPLIERS, "arch")
        rows = [self.extend(word, width, signed) for word in words]
        if arch == "array":
            total = self.constant(0, width)
            for row in rows:
                total = self.add(total, row, arch=adder)[0]
            return total
        columns = [[row[i] for row in rows if row[i]] for i in range(width)]
        return self._reduce(columns, arch, adder)

    def _reduce(self, columns, arch, adder):
        width = len(columns)

        def compress(column, count, sums, carries):
            column.sort(key=self.level, reverse=True)
            a, b = column.pop(), column.pop()
            c = column.pop() if count == 3 else 0
            half = self.xor(a, b)
            sums.append(self.xor(half, c))
            carries.append(self.or_(self.and_(a, b), self.and_(half, c)))

        while max(map(len, columns), default=0) > 2:
            target = 2
            while target * 3 // 2 < max(map(len, columns)):
                target = target * 3 // 2
            after = [[] for _ in range(width + 1)]
            for i, column in enumerate(columns):
                column = list(column)
                if arch == "wallace":
                    while len(column) >= 2:
                        compress(column, min(3, len(column)), after[i], after[i + 1])
                else:  # dadda: compress only as far as this stage's target height
                    while column and len(column) + len(after[i]) > target:
                        excess = len(column) + len(after[i]) - target
                        compress(column, 2 if excess == 1 or len(column) == 2 else 3, after[i], after[i + 1])
                after[i].extend(column)
            columns = after[:width]
        first = [column[0] if column else 0 for column in columns]
        second = [column[1] if len(column) > 1 else 0 for column in columns]
        return self.add(first, second, arch=adder)[0]

    # Multipliers and counters

    def mul(self, a, b, signed=False, arch="array", adder="ripple"):
        """Full product, len(a) + len(b) bits. signed treats both as two's complement."""
        width = len(a) + len(b)
        rows = []
        for j, y in enumerate(b):
            row = [self.and_(x, y) for x in a]
            if signed:  # Baugh-Wooley: invert the terms that involve exactly one sign bit
                row = [bit ^ ((i == len(a) - 1) != (j == len(b) - 1)) for i, bit in enumerate(row)]
            rows.append(self.extend([0] * j + row, width))
        if signed:
            for position in (len(a) - 1, len(b) - 1, width - 1):
                rows.append(self.constant(1 << position, width))
        return self.add_many(rows, width, arch, adder)

    def popcount(self, bits, arch="compress", adder="ripple"):
        """Number of ones in bits, as a word of len(bits).bit_length() bits."""
        _choice(arch, COUNTERS, "arch")
        if not bits:
            raise ValueError("popcount needs at least one bit")
        width = len(bits).bit_length()
        if arch == "compress":
            return self._reduce([list(bits)] + [[] for _ in range(width - 1)], "dadda", adder)

        def count(part):
            if len(part) == 1:
                return part
            left, right = count(part[:len(part) // 2]), count(part[len(part) // 2:])
            size = max(len(left), len(right))
            total, carry = self.add(self.extend(left, size), self.extend(right, size), arch=adder)
            return [*total, carry]

        return self.extend(count(list(bits)), width)

    # Comparators, minimum and maximum

    def equal(self, a, b):
        _same(a, b)
        return self.all_([self.xor(x, y) ^ 1 for x, y in zip(a, b)])

    def less(self, a, b, signed=False, arch="ripple"):
        """1 when a < b."""
        _same(a, b)
        _choice(arch, COMPARATORS, "comparator")
        if signed:
            a, b = [*a[:-1], a[-1] ^ 1], [*b[:-1], b[-1] ^ 1]
        if arch == "ripple":
            result = 0
            for x, y in zip(a, b):
                result = self.mux(self.xor(x, y), y, result)
            return result

        def compare(low, high):
            if high - low == 1:
                return self.and_(a[low] ^ 1, b[low]), self.xor(a[low], b[low]) ^ 1
            middle = (low + high) // 2
            (less0, equal0), (less1, equal1) = compare(low, middle), compare(middle, high)
            return self.or_(less1, self.and_(equal1, less0)), self.and_(equal1, equal0)

        return compare(0, len(a))[0]

    def min_(self, a, b, signed=False, arch="ripple"):
        return self.mux_word(self.less(a, b, signed, arch), a, b)

    def max_(self, a, b, signed=False, arch="ripple"):
        return self.mux_word(self.less(a, b, signed, arch), b, a)

    # Selection and shifting

    def decode(self, select, enable=1):
        """One-hot list of 2^len(select) bits: bit k is 1 when select == k and enable."""
        if len(select) > MAX_INPUTS:
            raise ValueError(f"select words are limited to {MAX_INPUTS} bits")
        lines = [enable]
        for bit in select:
            lines = [self.and_(line, bit ^ 1) for line in lines] + [self.and_(line, bit) for line in lines]
        return lines

    def choose(self, select, choices):
        """choices[select] as a multiplexer tree; select values past the list give zero."""
        if len(select) > MAX_INPUTS:
            raise ValueError(f"select words are limited to {MAX_INPUTS} bits")
        if not choices or len(choices) > 1 << len(select):
            raise ValueError("choose needs 1 to 2^len(select) words")
        for word in choices:
            _same(word, choices[0])
        layer = list(choices) + [self.constant(0, len(choices[0]))] * ((1 << len(select)) - len(choices))
        for bit in select:
            layer = [self.mux_word(bit, layer[i + 1], layer[i]) for i in range(0, len(layer), 2)]
        return layer[0]

    def shift(self, a, amount, right=False, fill="zero"):
        """Barrel shifter: a shifted (fill zero or sign) or rotated (fill rotate) by amount."""
        _choice(fill, FILLS, "fill")
        if fill == "sign" and not right:
            raise ValueError("sign fill needs a right shift")
        n, word = len(a), list(a)
        for k, bit in enumerate(amount):
            step = pow(2, k, n) if fill == "rotate" else min(1 << k, n)
            top = word[-1] if fill == "sign" else 0
            if fill == "rotate":
                moved = word[step:] + word[:step] if right else word[n - step:] + word[:n - step]
            elif right:
                moved = word[step:] + [top] * step
            else:
                moved = [0] * step + word[:n - step]
            word = self.mux_word(bit, moved, word)
        return word

    def priority(self, bits, lowest=False):
        """Return (index, valid): the index of the highest (or lowest) 1 in bits.
        index is zero when no bit is set, and valid tells the two cases apart."""
        if not bits:
            raise ValueError("priority needs at least one bit")
        size = max(1, (len(bits) - 1).bit_length())

        def search(low, count):
            if count == 1:
                return [], bits[low]
            half = 1 << ((count - 1).bit_length() - 1)
            (first, valid0), (second, valid1) = search(low, half), search(low + half, count - half)
            second = self.extend(second or [0], len(first)) if first else []
            if lowest:  # the upper half counts only when the lower half is empty
                use_upper = self.and_(valid0 ^ 1, valid1)
            else:
                use_upper = valid1
            index = self.mux_word(use_upper, second, first) if first else []
            return [*index, use_upper], self.or_(valid0, valid1)

        index, valid = search(0, len(bits))
        return [self.and_(bit, valid) for bit in self.extend(index or [0], size)], valid

    # Results

    def output(self, *values):
        """Append output bits: each value is a literal or a word."""
        for value in values:
            self.outputs.extend([value] if isinstance(value, int) else value)

    def aig(self):
        """The graph as an aigtools.Aig, which measures, checks and writes it."""
        if not self.outputs:
            raise ValueError("call output() before aig()")
        graph = aigtools.Aig(list(range(1, self.inputs + 1)), list(self.outputs), dict(self._gates))
        if self.inputs > MAX_INPUTS or len(self.outputs) > MAX_OUTPUTS or graph.ands > MAX_ANDS:
            raise ValueError(f"over the AIGER limits of {MAX_INPUTS} inputs, {MAX_OUTPUTS} outputs and "
                             f"{MAX_ANDS} ANDs: {self.inputs}, {len(self.outputs)}, {graph.ands}")
        return graph


def _two(b):
    if len(b.words) not in (2, 3) or (len(b.words) == 3 and len(b.words[2]) != 1):
        raise ValueError("add takes two words and optionally a 1-bit carry-in")
    return b.words


def _words(b, count):
    if len(b.words) != count:
        raise ValueError(f"this operation takes {count} input words, not {len(b.words)}")
    return b.words


def _add(b, **options):
    x, y, *carry = _two(b)
    return b.add(x, y, carry[0][0] if carry else 0, **options)


def _mux(b):
    if len(b.words) < 2:
        raise ValueError("mux takes a select word and then the choices")
    return [b.choose(b.words[0], b.words[1:])]


# name: (options it accepts, outputs from the builder, help)
OPERATIONS = {
    "add": (("arch",), _add, "words a,b[,carry-in]; outputs sum, carry"),
    "sub": (("arch",), lambda b, **o: b.sub(*_words(b, 2), **o), "words a,b; outputs a-b, borrow"),
    "compare": (("arch", "signed"), lambda b, **o: [b.equal(*_words(b, 2)), b.less(*b.words, **o)],
                "words a,b; outputs a==b, a<b; arch ripple or tree"),
    "min": (("arch", "signed"), lambda b, **o: [b.min_(*_words(b, 2), **o)], "words a,b; arch ripple or tree"),
    "max": (("arch", "signed"), lambda b, **o: [b.max_(*_words(b, 2), **o)], "words a,b; arch ripple or tree"),
    "abs": (("arch",), lambda b, **o: [b.abs_(*_words(b, 1), **o)], "signed word a; outputs |a|"),
    "absdiff": (("arch", "signed"), lambda b, **o: [b.absdiff(*_words(b, 2), **o)], "words a,b; outputs |a-b|"),
    "mul": (("arch", "adder", "signed"), lambda b, **o: [b.mul(*_words(b, 2), **o)],
            "words a,b; outputs the full product; arch array, wallace or dadda"),
    "popcount": (("arch", "adder"), lambda b, **o: [b.popcount(*_words(b, 1), **o)],
                 "word a; outputs the number of ones; arch compress or tree"),
    "priority": (("lowest",), lambda b, **o: b.priority(*_words(b, 1), **o),
                 "word a; outputs the index of the highest (--lowest) one, valid"),
    "shift": (("right", "fill"), lambda b, **o: [b.shift(*_words(b, 2), **o)],
              "words a,amount; fill zero, sign or rotate"),
    "decode": ((), lambda b: b.decode(*_words(b, 1)), "word s; outputs the 2^width one-hot bits"),
    "mux": ((), _mux, "words select,c0,c1,...; outputs c[select]"),
}


def _widths(text):
    try:
        return [int(part) for part in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected comma-separated widths: {text}")


def main(argv=None):
    listing = "\n".join(f"  {name:9} {entry[2]}" for name, entry in OPERATIONS.items())
    parser = argparse.ArgumentParser(prog="aigwords", description=__doc__.split("\n\n")[0],
                                     epilog="operations:\n" + listing,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument("out", help="output file, binary for .aig and ASCII otherwise")
    parser.add_argument("--widths", type=_widths, required=True, help="input word widths, for example 8,8")
    parser.add_argument("--arch", help=f"add, sub, abs, absdiff: {', '.join(ADDERS)}; mul: {', '.join(MULTIPLIERS)}; "
                             f"compare, min, max: {', '.join(COMPARATORS)}; popcount: {', '.join(COUNTERS)}")
    parser.add_argument("--adder", choices=ADDERS, help="adder used inside mul and popcount")
    parser.add_argument("--signed", action="store_true", default=None)
    parser.add_argument("--lowest", action="store_true", default=None)
    parser.add_argument("--right", action="store_true", default=None)
    parser.add_argument("--fill", choices=FILLS)
    args = parser.parse_args(argv)
    accepted, function, _ = OPERATIONS[args.operation]
    options = {name: value for name in ("arch", "adder", "signed", "lowest", "right", "fill")
               if (value := getattr(args, name)) is not None}
    unused = sorted(set(options) - set(accepted))
    if unused:
        parser.error(f"{args.operation} does not take --{unused[0]}")
    try:
        builder = Builder(*args.widths)
        builder.output(*function(builder, **options))
        graph = builder.aig()
        graph.write(args.out)
    except (OSError, ValueError) as error:
        print(f"aigwords: {error}", file=sys.stderr)
        return 2
    print(json.dumps(dict(path=args.out, inputs=len(graph.inputs), outputs=len(graph.outputs),
                          ands=graph.ands, depth=graph.depth)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
