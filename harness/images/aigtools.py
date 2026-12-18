"""Read, measure, check and write combinational AIGER graphs.

The rules match the host verifier: ASCII (aag) or binary (aig) AIGER with
at most 16 inputs, 256 outputs and 100,000 ANDs, no latches. ANDs counts
the ANDs reachable from the outputs. Inputs and constants have depth 0,
inversion adds no depth, and an AND is one level above its deeper fanin.
These results only guide the search: submit decides.

    from aigtools import Aig
    g = Aig.read("/work/best.aig")
    print(g.ands, g.depth)
    print(g.check())  # against /task, for example {"equivalent": False, "counterexample": 5, ...}
    g.write("/work/clean.aig")  # keeps only reachable ANDs, binary or ASCII by suffix

From a shell: python3 -m aigtools /work/a.aig /work/b.aag
Convert ASCII to binary for ABC: python3 -m aigtools --convert in.aag out.aig
"""

import io
import json
from pathlib import Path
import sys

_BLOCK = 4096


def _numbers(line, count):
    fields = line.split()
    if len(fields) != count or any(len(f) > 9 or not f.isdigit() for f in fields):
        raise ValueError("expected unsigned decimal fields")
    return [int(f) for f in fields]


def _delta(stream):
    value = 0
    for shift in (0, 7, 14):
        byte = stream.read(1)
        if not byte:
            break
        value |= (byte[0] & 127) << shift
        if byte[0] < 128:
            return value
    raise ValueError("invalid binary delta")


def _parse(data):
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("AIGER too large")
    stream = io.BytesIO(data)

    def line():
        raw = stream.readline(256)
        if not raw.endswith(b"\n"):
            raise ValueError("missing or overlong AIGER line")
        return raw

    header = line().split()
    if len(header) not in range(6, 11) or header[0] not in (b"aag", b"aig"):
        raise ValueError("invalid header")
    maximum, n, latches, m, count, *props = _numbers(b" ".join(header[1:]), len(header)-1)
    if latches or any(props):
        raise ValueError("expected combinational graph without properties")
    if not (n <= 16 and 1 <= m <= 256 and count <= 100000 and n+count <= maximum <= 1000000):
        raise ValueError("invalid dimensions or format limit exceeded")
    binary = header[0] == b"aig"
    if binary and maximum != n + count:
        raise ValueError("binary IDs must be dense")
    inputs = list(range(1, n+1))
    defined = {0}

    def define(lit):
        var = lit >> 1
        if lit & 1 or var in defined or var > maximum:
            raise ValueError("invalid or repeated variable")
        defined.add(var)
        return var

    for i in range(n):
        inputs[i] = define(2*(i+1) if binary else _numbers(line(), 1)[0])
    outputs = [_numbers(line(), 1)[0] for _ in range(m)]
    gates = {}
    for i in range(count):
        if binary:
            lhs = 2*(n+i+1)
            a = lhs - _delta(stream)
            b = a - _delta(stream)
            if not 0 <= b <= a < lhs:
                raise ValueError("invalid binary AND")
        else:
            lhs, a, b = _numbers(line(), 3)
        gates[define(lhs)] = (a, b)

    symbols = set()
    for raw in stream:
        name, space, text = raw.rstrip(b"\r\n").partition(b" ")
        if name == b"c" and not space:
            break
        if name[:1] not in (b"i", b"o") or not space or not text:
            raise ValueError("invalid symbol or trailing data")
        index = _numbers(name[1:], 1)[0]
        key = name[:1], index
        if index >= (n if name[:1] == b"i" else m) or key in symbols:
            raise ValueError("invalid symbol index")
        symbols.add(key)
    return inputs, outputs, gates


def _order(inputs, outputs, gates):
    levels = dict.fromkeys([0, *inputs], 0)
    order = []
    active = set()

    def visit(root):
        stack = [(root, False)]
        while stack:
            node, finish = stack.pop()
            if node in levels:
                continue
            if node not in gates:
                raise ValueError("undefined literal")
            a, b = gates[node]
            if finish:
                levels[node] = 1 + max(levels[a >> 1], levels[b >> 1])
                active.remove(node)
                order.append(node)
            else:
                if node in active:
                    raise ValueError("cycle")
                active.add(node)
                stack.extend(((node, True), (a >> 1, False), (b >> 1, False)))

    for lit in outputs:
        visit(lit >> 1)
    reachable = order.copy()
    for node in gates:
        visit(node)
    return reachable, max(levels[lit >> 1] for lit in outputs), levels


def task_function(task="/task"):
    """Return (inputs, outputs, g) where g(x) is the task function on packed input x."""
    task = Path(task)
    case = json.loads((task / "case.json").read_text())
    env = {}
    exec(compile((task / "function.py").read_text(), str(task / "function.py"), "exec"), env)
    f, fields = env["f"], case.get("fields")

    def packed(x):
        if fields is None:
            return f(x)
        args = []
        for width in fields:
            x, field = divmod(x, 1 << width)
            args.append(field)
        return f(*args)

    return case["inputs"], case["outputs"], packed


class Aig:
    """A parsed graph. inputs are variable IDs, outputs literals, gates {var: (lit, lit)}."""

    def __init__(self, inputs, outputs, gates):
        self.inputs, self.outputs, self.gates = inputs, outputs, gates
        self.order, self.depth, self.levels = _order(inputs, outputs, gates)
        self.ands = len(self.order)

    @classmethod
    def parse(cls, data: bytes):
        return cls(*_parse(data))

    @classmethod
    def read(cls, path):
        return cls.parse(Path(path).read_bytes())

    def simulate(self, start, block):
        """Return one int per output; bit k is the output on packed input start + k."""
        if start < 0 or block < 1:
            raise ValueError("start must be non-negative and block positive")
        mask = (1 << block) - 1
        values = {0: 0}
        for i, var in enumerate(self.inputs):
            # Input i is 1 on the upper half of every period of 2 * stride inputs. Lay out
            # whole periods from the period that holds start, then drop the inputs before it.
            stride = 1 << i
            period = 2 * stride
            offset = start % period
            count = -(-(offset + block) // period)
            ones = ((1 << stride) - 1) << stride
            pattern = ones * (((1 << (period * count)) - 1) // ((1 << period) - 1))
            values[var] = (pattern >> offset) & mask

        def read(lit):
            return values[lit >> 1] ^ (mask if lit & 1 else 0)

        for node in self.order:
            a, b = self.gates[node]
            values[node] = read(a) & read(b)
        return [read(lit) for lit in self.outputs]

    def value(self, x):
        """Return the packed output word on packed input x, output 0 as the low bit."""
        return sum((bit & 1) << i for i, bit in enumerate(self.simulate(x, 1)))

    def check(self, task="/task"):
        """Compare every input with the task function and return the smallest counterexample."""
        n, m, function = task_function(task)
        if (n, m) != (len(self.inputs), len(self.outputs)):
            raise ValueError(f"graph has {len(self.inputs)} inputs and {len(self.outputs)} "
                             f"outputs, the task {n} and {m}")
        width = 1 << n
        block = min(width, _BLOCK)
        failure = None
        for start in range(0, width, block):
            words = [function(x) for x in range(start, start + block)]
            got = self.simulate(start, block)
            diff = 0
            for i, row in enumerate(got):
                expected = sum(((word >> i) & 1) << k for k, word in enumerate(words))
                diff |= row ^ expected
            if diff:
                failure = start + (diff & -diff).bit_length() - 1
                break
        result = dict(equivalent=failure is None, ands=self.ands, depth=self.depth,
                      counterexample=failure)
        if failure is not None:
            result.update(expected=function(failure), got=self.value(failure))
        limit = json.loads((Path(task) / "case.json").read_text()).get("depth")
        if limit is not None and self.depth > limit:
            result.update(depth_limit=limit, hint=(
                f"depth {self.depth} is over the limit {limit}; --max-depth below the current "
                f"depth is an error, so in aig first run rewrite -d --rounds 0, then "
                f"kick3 --max-depth {limit} (see /opt/eda/README.txt)"))
        return result

    def write(self, path):
        """Write the reachable cone with dense IDs: binary for .aig, ASCII otherwise."""
        n = len(self.inputs)
        ids = {0: 0, **{var: i + 1 for i, var in enumerate(self.inputs)}}
        for i, node in enumerate(self.order):
            ids[node] = n + i + 1

        def lit(old):
            return 2 * ids[old >> 1] | (old & 1)

        header = f"{n + self.ands} {n} 0 {len(self.outputs)} {self.ands}\n"
        outputs = "".join(f"{lit(o)}\n" for o in self.outputs)
        gates = []
        for node in self.order:
            a, b = sorted((lit(x) for x in self.gates[node]), reverse=True)
            gates.append((2 * ids[node], a, b))
        if str(path).endswith(".aig"):
            body = bytearray()
            for lhs, a, b in gates:
                for delta in (lhs - a, a - b):
                    while delta >= 128:
                        body.append(delta & 127 | 128)
                        delta >>= 7
                    body.append(delta)
            Path(path).write_bytes(("aig " + header + outputs).encode() + bytes(body))
        else:
            inputs = "".join(f"{2 * (i + 1)}\n" for i in range(n))
            rows = "".join(f"{lhs} {a} {b}\n" for lhs, a, b in gates)
            Path(path).write_text("aag " + header + inputs + outputs + rows)


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    if argv[0] == "--convert":
        if len(argv) != 3:
            print("usage: python3 -m aigtools --convert IN OUT (binary for .aig)", file=sys.stderr)
            return 2
        try:
            graph = Aig.read(argv[1])
            graph.write(argv[2])
        except (OSError, ValueError) as error:
            print(json.dumps(dict(path=argv[1], error=str(error))), flush=True)
            return 1
        print(json.dumps(dict(path=argv[2], ands=graph.ands, depth=graph.depth)), flush=True)
        return 0
    task = "/task"
    if argv[0] == "--task":
        task, argv = argv[1], argv[2:]
    status = 0
    for path in argv:
        try:
            result = Aig.read(path).check(task)
        except (OSError, ValueError) as error:
            result, status = dict(error=str(error)), 1
        print(json.dumps(dict(path=path, **result)), flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
