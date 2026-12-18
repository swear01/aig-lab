"""Build an equivalent starting AIG for the task from its full truth table.

The function in /task/function.py is evaluated on every input, each output
becomes one truth table, and ABC turns the tables into a graph. The default
flow builds a BDD and writes it as multiplexers before a dc2 pass. The result is
equivalent by construction, but it is a starting point, not a good answer:
for complex functions it can be large or deep. Optimize it further, or build
a structural circuit instead.

    python3 -m taskaig /work/start.aig
    python3 -m taskaig /work/start.aig --flow "strash; dc2"

It prints one JSON line with the ANDs, the depth and the task's depth limit.
The exit status is 1 when the graph exceeds 100,000 ANDs or ABC fails.
"""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

DEFAULT_FLOW = "collapse; muxes; strash; dc2"
MAX_ANDS = 100000


def task_function(task="/task"):
    """Return (inputs, outputs, depth, g) where g(x) is the task function on packed input x."""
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

    return case["inputs"], case["outputs"], case["depth"], packed


def truth_tables(task="/task"):
    """Return one hexadecimal truth table per output, most significant minterm first."""
    n, m, _, function = task_function(task)
    rows = [0] * m
    for x in range(1 << n):
        value = function(x)
        for i in range(m):
            if value >> i & 1:
                rows[i] |= 1 << x
    digits = max(1, (1 << n) // 4)
    return [format(row, f"0{digits}x") for row in rows]


def build(output, task="/task", flow=DEFAULT_FLOW, abc="abc", timeout=None):
    """Write the graph to output and return its ANDs, depth and the task's depth limit."""
    n, m, limit, _ = task_function(task)
    if n < 2:
        raise ValueError("ABC truth tables need at least 2 inputs")
    output = Path(output).resolve()
    tables = output.with_name(output.name + ".truth")
    tables.write_text("\n".join(truth_tables(task)) + "\n")
    script = f"read_truth -f {tables}; {flow}; print_stats; write_aiger {output}"
    result = subprocess.run([abc, "-c", script], capture_output=True, text=True, timeout=timeout)
    stats = re.findall(r"i/o =\s*(\d+)/\s*(\d+).*?and =\s*(\d+)\s+lev =\s*(\d+)", result.stdout)
    if result.returncode or not stats or not output.exists():
        raise RuntimeError("ABC failed: " + (result.stdout + result.stderr)[-2000:])
    inputs, outputs, ands, depth = map(int, stats[-1])
    if (inputs, outputs) != (n, m):
        raise RuntimeError(f"ABC produced {inputs} inputs and {outputs} outputs, expected {n} and {m}")
    return dict(path=str(output), ands=ands, depth=depth, depth_limit=limit,
                within_limits=ands <= MAX_ANDS and depth <= limit)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", help="AIGER file to write, binary for .aig")
    parser.add_argument("--task", default="/task")
    parser.add_argument("--flow", default=DEFAULT_FLOW, help=f"ABC commands after read_truth (default: {DEFAULT_FLOW})")
    parser.add_argument("--timeout", type=float, help="seconds before ABC is stopped")
    args = parser.parse_args(argv)
    try:
        result = build(args.output, args.task, args.flow, timeout=args.timeout)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps(dict(error=str(error))), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0 if result["ands"] <= MAX_ANDS else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
