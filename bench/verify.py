"""Independent exhaustive verifier for small combinational AIGER submissions.

Format limits: 20 inputs, 256 outputs, 100,000 ANDs, max variable ID
1,000,000, 8 MiB AIGER, 65 MiB truth data
(64 outputs at 20 inputs). No latches or properties.
Simulation uses 4096-bit blocks. The runner still enforces host time/RAM.
"""

import io

_BLOCK = 4096
MAX_INPUTS = 20
MAX_ANDS = 100000
MAX_TRUTH = 65 * 1024 * 1024


def _numbers(line, count, where, first=1):
    fields = line.split()
    if len(fields) != count:
        expected = "one unsigned decimal field" if count == 1 else f"{count} unsigned decimal fields"
        raise ValueError(f"{where} has {len(fields)} fields. Write {expected}.")
    for i, field in enumerate(fields, first):
        if len(field) > 9 or not field.isdigit():
            raise ValueError(f"{where}, field {i} must contain 1 to 9 decimal digits.")
    return [int(f) for f in fields]


def _delta(stream):
    value = 0
    for shift in (0, 7, 14):
        byte = stream.read(1)
        if not byte:
            raise ValueError(f"Missing binary delta at byte offset {stream.tell()}. "
                             "Write two complete variable-length deltas per AND.")
        value |= (byte[0] & 127) << shift
        if byte[0] < 128:
            return value
    raise ValueError(f"Binary delta continues past byte offset {stream.tell() - 1}. "
                     "Use at most three bytes and clear the last continuation bit.")


def _parse(data):
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("AIGER too large")
    stream = io.BytesIO(data)
    number = 0

    def line():
        nonlocal number
        number += 1
        raw = stream.readline(256)
        if not raw:
            raise ValueError(f"Missing AIGER line {number}. Check the header counts and supply all records.")
        if not raw.endswith(b"\n"):
            raise ValueError(f"AIGER line {number} needs a newline within 256 bytes.")
        return raw

    def record(label, count=1):
        raw = line()
        return _numbers(raw, count, f"line {number} ({label})")

    header = line().split()
    if len(header) not in range(6, 11) or header[0] not in (b"aag", b"aig"):
        raise ValueError("Invalid header on line 1. Write 'aag M I 0 O A' for ASCII or 'aig M I 0 O A' for binary.")
    maximum, n, latches, m, count, *props = _numbers(b" ".join(header[1:]), len(header)-1, "line 1", first=2)
    if latches or any(props):
        raise ValueError("Header line 1 must describe a combinational graph. Set latch and property counts to zero.")
    if not (n <= MAX_INPUTS and 1 <= m <= 256 and count <= MAX_ANDS and n+count <= maximum <= 1000000):
        raise ValueError(f"Invalid header dimensions on line 1. Require I <= {MAX_INPUTS}, 1 <= O <= 256, "
                         f"A <= {MAX_ANDS} and I + A <= M <= 1000000.")
    binary = header[0] == b"aig"
    if binary and maximum != n + count:
        raise ValueError("Binary IDs must be dense. Set M = I + A on line 1.")
    inputs = list(range(1, n+1))
    defined = {0}

    def define(lit):
        var = lit >> 1
        if lit & 1 or var in defined or var > maximum:
            raise ValueError(f"Invalid or repeated literal {lit} on line {number}. "
                             f"Use a fresh even literal from 2 to {2 * maximum}.")
        defined.add(var)
        return var

    for i in range(n):
        inputs[i] = define(2*(i+1) if binary else record("input")[0])
    outputs = [record("output")[0] for _ in range(m)]
    gates = {}
    for i in range(count):
        if binary:
            offset = stream.tell()
            lhs = 2*(n+i+1)
            a = lhs - _delta(stream)
            b = a - _delta(stream)
            if not 0 <= b <= a < lhs:
                raise ValueError(f"Invalid binary AND at byte offset {offset}. "
                                 "Encode lhs - a and a - b for 0 <= b <= a < lhs.")
        else:
            lhs, a, b = record("AND lhs rhs rhs", 3)
        gates[define(lhs)] = (a, b)

    # Check references after reading all gates because ASCII allows forward references.
    for i, literal in enumerate(outputs, 2 if binary else n + 2):
        if literal >> 1 not in defined:
            raise ValueError(f"Undefined output literal {literal} on line {i}. Reference an input, gate or constant.")
    if not binary:
        for i, rhs in enumerate(gates.values(), n + m + 2):
            for literal in rhs:
                if literal >> 1 not in defined:
                    raise ValueError(f"Undefined AND operand {literal} on line {i}. Define its variable or fix the ID.")

    symbols = set()
    for raw in stream:
        number += 1
        where = f"byte offset {stream.tell() - len(raw)}" if binary else f"line {number}"
        name, space, text = raw.rstrip(b"\r\n").partition(b" ")
        if name == b"c" and not space:
            break
        if name[:1] not in (b"i", b"o") or not space or not text:
            if not raw.strip():
                raise ValueError(f"Extra blank line at {where}. Remove the blank line from stdout.")
            raise ValueError(f"Invalid symbol or trailing data at {where}. "
                             "Send logs to stderr and write only 'iN name', 'oN name' or a 'c' comment marker here.")
        index = _numbers(name[1:], 1, f"symbol index at {where}")[0]
        key = name[:1], index
        if index >= (n if name[:1] == b"i" else m) or key in symbols:
            raise ValueError(f"Invalid or repeated symbol index {index} at {where}. "
                             "Use each zero-based index once within the declared input or output count.")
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
            a, b = gates[node]
            if finish:
                levels[node] = 1 + max(levels[a >> 1], levels[b >> 1])
                active.remove(node)
                order.append(node)
            else:
                if node in active:
                    line = len(inputs) + len(outputs) + 2 + list(gates).index(node)
                    raise ValueError(f"Cycle through AND literal {2 * node} on line {line}. Remove feedback edges.")
                active.add(node)
                stack.extend(((node, True), (a >> 1, False), (b >> 1, False)))

    for lit in outputs:
        visit(lit >> 1)
    reachable = order.copy()
    for node in gates:
        visit(node)
    return reachable, max(levels[lit >> 1] for lit in outputs)


def truth_rows(truth: bytes, inputs: int, outputs: int):
    if len(truth) > MAX_TRUTH:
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
        raise ValueError("Candidate I/O dimensions on line 1 do not match the specification. "
                         "Use the required input and output counts in fields 3 and 5.")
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
