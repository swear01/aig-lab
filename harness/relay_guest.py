"""Wall-clock ABC and exact resynthesis relay. No model or truth file in the guest."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import subprocess
import sys
from threading import Lock
import time

from harness.baseline_guest import cpu, size
from harness.slots import PROBE
from harness.relay_logic import Window, cpu_pairs


def keep(front, graph):
    _, area, depth = graph
    if any(a <= area and d <= depth for _, a, d in front):
        return False
    front[:] = [g for g in front if g[1] < area or g[2] < depth]
    front.append(graph)
    return True


def run(cfg, mode, seed, starts, depth, pairs=cpu_pairs):
    front = []
    templates = [(path.read_bytes(), *size(path)) for path in starts]
    for graph in templates:
        keep(front, graph)
    flows = cfg["short_flows"]
    long = cfg["extra_flows"]
    lock = Lock()
    start = time.monotonic()
    end = start + cfg["wall_seconds"]

    def remaining_time():
        remaining = end - time.monotonic()
        if "cpu_seconds" in cfg:
            remaining = min(remaining, (cfg["cpu_seconds"] - cpu()) / cfg["jobs"])
        return remaining

    def worker(index):
        rng = random.Random(f"{seed}:{index}")
        stats = Counter()
        exact = index >= cfg["abc_workers"] and mode not in ("short", "mixed")
        current = None
        steps = 0
        src, dst = Path(f"/work/{index}.aig"), Path(f"/work/{index}-out.aig")
        while remaining_time() > 0:
            if current is None or steps >= cfg["walk_steps"] or rng.random() < cfg["restart"]:
                with lock:
                    if rng.random() < cfg["template_probability"]:
                        current = rng.choice(templates)
                        stats["template"] += 1
                    elif rng.random() < cfg["headline_probability"]:
                        current = min(front, key=lambda g: (max(0, g[2] - depth), g[1]))
                    else:
                        current = rng.choice(front)
                anchor = current[1]
                steps = 0
            steps += 1
            if exact:
                deadline = time.monotonic() + remaining_time()
                move = Window(current[0]).search(cfg, rng, mode, deadline, stats, pairs)
                if not move:
                    current = None
                    continue
                trial, op = move
            else:
                slow = rng.random() < cfg["long_probability"] and mode != "short"
                flow = rng.choice(long if slow else flows).replace("{seed}", str(rng.getrandbits(cfg["seed_bits"])))
                src.write_bytes(current[0])
                dst.unlink(missing_ok=True)
                remaining = remaining_time()
                if remaining <= 0:
                    break
                try:
                    subprocess.run(["abc", "-c", f"read_aiger {src}; {flow}; strash; write_aiger {dst}"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                                   timeout=min(cfg["flow_seconds"], remaining))
                    trial = dst.read_bytes(), *size(dst)
                except subprocess.TimeoutExpired:
                    stats["timeout"] += 1
                    continue
                except (subprocess.CalledProcessError, FileNotFoundError):
                    stats["unfinished"] += 1
                    continue
                op = "long" if slow else "short"
            with lock:
                if remaining_time() <= 0:
                    break
                stats[op] += 1
                if op in ("neutral", "grow") and trial[1] > anchor + cfg["growth"]:
                    current = None
                    continue
                if keep(front, trial):
                    stats[op + "_front"] += 1
                    current = trial
                    anchor = trial[1]
                elif trial[1] <= anchor + cfg["growth"] and trial[2] <= max(current[2], depth):
                    current = trial
                else:
                    current = None
        return stats

    with ThreadPoolExecutor(cfg["jobs"]) as pool:
        counts = list(pool.map(worker, range(cfg["jobs"])))
    report = dict(counts=counts, cpu=cpu(), wall=time.monotonic() - start)
    report["cgroup"] = json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-S", "-c", PROBE]))
    return front, report


if __name__ == "__main__":
    cfg = json.loads(Path(sys.argv[1]).read_bytes())
    mode, seed = sys.argv[2:4]
    source = Path("/starts")
    starts = sorted(source.glob("*.aig"))
    front, report = run(cfg, mode, int(seed), starts, int(sys.argv[4]))
    report["front"] = []
    for i, (graph, area, depth) in enumerate(front):
        name = f"{i}.aig"
        Path("/out", name).write_bytes(graph)
        report["front"].append(dict(file=name, ands=area, depth=depth))
    print(json.dumps(report))
