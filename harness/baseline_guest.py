"""Classical search inside the solver container. The host prepends CONFIG, VERILOG, SEED and MAX_ANDS.

Only Yosys and ABC change the circuit. Each worker keeps one graph, applies a random
flow from the configuration and moves to the result unless it grows by more than the
slack. The best graph is saved whenever the CPU time of the container crosses a checkpoint.
"""

import base64
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import threading
import time
import zlib


def cpu():
    """CPU seconds of the whole container, including running jobs."""
    line = Path("/sys/fs/cgroup/cpu.stat").read_text().split("\n", 1)[0]
    return int(line.split()[1]) / 1e6


def size(path):
    """ANDs and depth of a strashed binary AIGER file written by ABC or by bdd()."""
    data = path.read_bytes()
    head, rest = data.split(b"\n", 1)
    _, inputs, _, outputs, ands = map(int, head.split()[1:6])
    roots = []
    for _ in range(outputs):
        line, rest = rest.split(b"\n", 1)
        roots.append(int(line))
    level = [0] * (inputs + ands + 1)
    at = 0

    def delta():
        nonlocal at
        value = shift = 0
        while True:
            byte = rest[at]
            at += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7

    for node in range(inputs + 1, inputs + ands + 1):
        a = 2 * node - delta()
        b = a - delta()
        level[node] = 1 + max(level[a >> 1], level[b >> 1])
    return ands, max(level[r >> 1] for r in roots)


def table():
    from function import f
    case = json.loads(Path("/task/case.json").read_bytes())
    n, m, fields = case["inputs"], case["outputs"], case.get("fields")
    if fields is None:
        return n, m, [f(x) for x in range(1 << n)]
    values = []
    for x in range(1 << n):
        args = []
        for width in fields:
            args.append(x & (1 << width) - 1)
            x >>= width
        values.append(f(*args))
    return n, m, values


def bdd(n, m, values, path, high_first=True):
    """Write a shared multiplexer graph with a fixed input order, built from the full table."""
    gates, seen = [], {}

    def gate(a, b):
        a, b = max(a, b), min(a, b)
        if b == 0 or a == b ^ 1:
            return 0
        if b == 1 or a == b:
            return a
        if (a, b) not in seen:
            gates.append((a, b))
            seen[a, b] = 2 * (n + len(gates))
        return seen[a, b]

    def mux(s, one, zero):
        if one == zero:
            return one
        return gate(gate(s, one) ^ 1, gate(s ^ 1, zero) ^ 1) ^ 1

    roots = []
    for bit in range(m):
        row = [v >> bit & 1 for v in values]
        for i in range(n):
            var = 2 * (i + 1 if high_first else n - i)
            cache = {}
            half = len(row) // 2
            pairs = zip(row[::2], row[1::2]) if high_first else zip(row[:half], row[half:])
            merged = []
            for pair in pairs:
                if pair not in cache:
                    cache[pair] = mux(var, pair[1], pair[0])
                merged.append(cache[pair])
            row = merged
        roots.append(row[0])

    def number(x):
        out = bytearray()
        while x > 127:
            out.append(x & 127 | 128)
            x >>= 7
        out.append(x)
        return out

    with open(path, "wb") as out:
        out.write(f"aig {n + len(gates)} {n} 0 {m} {len(gates)}\n".encode())
        out.writelines(f"{r}\n".encode() for r in roots)
        for i, (a, b) in enumerate(gates, 1):
            out.write(number(2 * (n + i) - a) + number(a - b))


class Search:
    def __init__(self, config, starts, depth, seed, max_ands):
        self.config, self.depth, self.seed, self.max_ands = config, depth, seed, max_ands
        self.lock = threading.Lock()
        self.began = time.monotonic()
        self.final = config["checkpoints_cpu_seconds"][-1]
        self.pending = list(config["checkpoints_cpu_seconds"])
        self.saved = []
        self.stats = [dict(flow=flow, runs=0, failed=0, improved=0) for flow in config["flows"]]
        self.starts = [(path, self.score(path)) for path in starts]
        self.best = min(self.starts, key=lambda g: g[1])

    def score(self, path):
        ands, depth = size(path)
        return max(0, depth - self.depth), ands, depth

    def snapshot(self, now, end=None):
        """Save the best graph known before a finished job is applied. Caller holds the lock."""
        while self.pending and (now >= self.pending[0] or end):
            path, (_, ands, depth) = self.best
            # The host cannot verify a larger graph, so only its size is reported.
            graph = None if ands > self.max_ands else base64.b64encode(zlib.compress(path.read_bytes(), 9)).decode()
            self.saved.append(dict(budget=self.pending.pop(0), cpu_seconds=round(now, 2),
                                   wall_seconds=round(time.monotonic() - self.began, 2), stopped=end,
                                   ands=ands, depth=depth, graph=graph))

    def grant(self):
        """CPU and wall limits of the next job, or None at the end. A job that finishes after
        the final budget is ignored, so parallel jobs may overlap that point."""
        seconds = math.ceil(min(self.final - cpu(), self.config["job_cpu_seconds"]))
        wall = self.config["wall_seconds"] - (time.monotonic() - self.began)
        return (seconds, wall) if seconds > 0 and wall > 0 else None

    def worker(self, index):
        rng = random.Random(f"{self.seed}:{index}")
        current = self.starts[index % len(self.starts)]
        step = 0
        while granted := self.grant():
            seconds, wall = granted
            step += 1
            flow = rng.randrange(len(self.stats))
            commands = self.config["flows"][flow].replace("{seed}", str(rng.randrange(1, 101)))
            target = Path(f"/work/w{index}-{step}.aig")
            try:
                subprocess.run(["sh", "-c", 'ulimit -t "$1"; exec abc -c "$2"', "abc", str(seconds),
                                f"read_aiger {current[0]}; {commands}; strash; write_aiger {target}"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=wall, check=True)
                # ABC stops at the first failed command and then writes no file, with status 0.
                result = target, self.score(target)
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                result = None
            with self.lock:
                now = cpu()
                self.snapshot(now)
                stat = self.stats[flow]
                stat["runs"] += 1
                if result is None:
                    stat["failed"] += 1
                elif result[1] < self.best[1] and now <= self.final:
                    stat["improved"] += 1
                    # Rename a copy, so that no reader sees a partial file.
                    shutil.copy(target, "/work/best.tmp")
                    os.replace("/work/best.tmp", "/work/best.aig")
                    self.best = Path("/work/best.aig"), result[1]
                previous = current
                if rng.random() < self.config["restart_probability"]:
                    copy = target.with_suffix(".restart.aig")
                    shutil.copy(self.best[0], copy)
                    current = copy, self.best[1]
                elif result and result[1][:2] <= (current[1][0], current[1][1] * (1 + self.config["slack"])):
                    current = result
            for old in {previous[0], target} - {current[0], *(path for path, _ in self.starts)}:
                old.unlink(missing_ok=True)

    def run(self):
        errors = []

        def guarded(index):
            try:
                self.worker(index)
            except BaseException as error:
                errors.append(repr(error))

        threads = [threading.Thread(target=guarded, args=(i,)) for i in range(self.config["jobs"])]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise RuntimeError("; ".join(errors))
        wall = time.monotonic() - self.began >= self.config["wall_seconds"]
        self.snapshot(cpu(), end="wall" if wall else "cpu")


def main(config, verilog, seed, max_ands):
    case = json.loads(Path("/task/case.json").read_bytes())
    if verilog is None:
        values = table()
        starts = [Path("/work/start-high.aig"), Path("/work/start-low.aig")]
        for path, high in zip(starts, (True, False)):
            bdd(*values, path, high)
    else:
        Path("ref.v").write_text(verilog)
        subprocess.run(["yosys", "-q", "-p", config["synthesis"]], stdout=subprocess.DEVNULL, check=True)
        starts = [Path("/work/start.aig")]
    setup = cpu()
    search = Search(config, starts, case["depth"], seed, max_ands)
    search.run()
    peak = Path("/sys/fs/cgroup/memory.peak")  # Absent before Linux 5.19.
    peak = int(peak.read_text()) >> 20 if peak.exists() else None
    print(json.dumps(dict(setup_cpu_seconds=round(setup, 2), memory_peak_mib=peak, checkpoints=search.saved, flows=search.stats,
                          starts=[dict(ands=s[1], depth=s[2]) for _, s in search.starts])))


if __name__ == "__main__":
    main(CONFIG, VERILOG, SEED, MAX_ANDS)
