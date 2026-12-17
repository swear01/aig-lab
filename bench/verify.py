"""Independent exhaustive verifier for small combinational AIGER submissions.

Format limits: 16 inputs, 256 outputs, 100,000 ANDs, max variable ID
1,000,000, 8 MiB AIGER, 17 MiB truth data. No latches or properties.
Simulation uses 4096-bit blocks. The runner still enforces host time/RAM.
"""

import io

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
    # ASCII IDs need not be topological. Validate dead gates too, but only
    # evaluate and count the union of output cones.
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
    return reachable, max(levels[lit >> 1] for lit in outputs)


def truth_rows(truth: bytes, inputs: int, outputs: int):
    if len(truth) > 17 * 1024 * 1024:
        raise ValueError("truth data too large")
    rows = truth.replace(b"\r\n", b"\n").removesuffix(b"\n").split(b"\n", outputs)
    if len(rows) != outputs or any(len(r) != 1 << inputs or r.strip(b"01") for r in rows):
        raise ValueError("truth shape or alphabet mismatch")
    return rows


def verify(data: bytes, truth: bytes, *, dimensions=None) -> dict:
    """Compare each PO against one binary row, rightmost bit for input zero.

    PI index zero is the low bit. Return the smallest failing packed input
    (None on success). Malformed or unsupported submissions raise ValueError.
    """
    inputs, outputs, gates = _parse(data)
    if dimensions is not None and dimensions != (len(inputs), len(outputs)):
        raise ValueError("candidate I/O dimensions do not match the specification")
    width = 1 << len(inputs)
    expected = [int(r, 2) for r in truth_rows(truth, len(inputs), len(outputs))]
    order, depth = _order(inputs, outputs, gates)
    block = min(width, _BLOCK)
    mask = (1 << block) - 1
    failure = None
    for start in range(0, width, block):
        values = {0: 0}
        for i, var in enumerate(inputs):
            stride = 1 << i
            if stride >= block:
                values[var] = mask if start & stride else 0
            else:
                values[var] = (mask // ((1 << stride) + 1)) << stride

        def read(lit):
            return values[lit >> 1] ^ (mask if lit & 1 else 0)

        for node in order:
            a, b = gates[node]
            values[node] = read(a) & read(b)
        diff = 0
        for lit, row in zip(outputs, expected):
            diff |= read(lit) ^ ((row >> start) & mask)
        if diff:
            failure = start + (diff & -diff).bit_length() - 1
            break

    return dict(equivalent=failure is None, ands=len(order),
                depth=depth, counterexample=failure)
