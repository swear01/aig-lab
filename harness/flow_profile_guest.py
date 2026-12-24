"""Run every ABC flow of a profile on every given graph and report its CPU time and result.

Runs inside the solver container. Jobs are shuffled so that slow phases of the host do not
fall on one flow. Graphs that improve on their source front are saved for the host verifier.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading

from harness.baseline_guest import cpu, size
from harness.slots import PROBE


def key(graph):
    """Digest of AIGER bytes without the trailing comment, where ABC writes the time."""
    end = graph.rfind(b"c\n")
    return hashlib.sha256(graph if end < 0 else graph[:end]).hexdigest()


def execute(command, seconds):
    """CPU seconds of one process and whether it hit the wall limit."""
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    expired = threading.Event()

    def stop():
        expired.set()
        process.kill()

    timer = threading.Timer(seconds, stop)
    timer.start()
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    timer.cancel()
    return usage.ru_utime + usage.ru_stime, expired.is_set()


def main():
    cfg = json.loads(Path("/config.json").read_bytes())
    states = json.loads(Path("/states/states.json").read_bytes())
    jobs = [(s, f, r) for s in range(len(states)) for f in range(len(cfg["flows"])) for r in range(cfg["repeats"])]
    random.Random(cfg["seed"]).shuffle(jobs)

    def job(item):
        s, f, repeat = item
        state = states[s]
        # Paired seeds: every flow sees the same seed on the same graph and repeat.
        seed = random.Random(f'{cfg["seed"]}:{s}:{repeat}').getrandbits(cfg["seed_bits"])
        target = Path(f"/work/{s}-{f}-{repeat}.aig")
        row = dict(state=s, flow=f, repeat=repeat)
        row["cpu"], expired = execute(
            ["abc", "-c", f'read_aiger /states/{state["file"]}; '
             f'{cfg["flows"][f].replace("{seed}", str(seed))}; strash; write_aiger {target}'], cfg["flow_seconds"])
        if expired or not target.exists():
            row["status"] = "timeout" if expired else "failed"
        else:
            data = target.read_bytes()
            ands, depth = size(target)
            name = key(data)
            row.update(status="done", ands=ands, depth=depth, graph=name)
            if not any(d <= depth and a <= ands for d, a in state["front"]):
                Path("/out", f"{name}.aig").write_bytes(data)
        target.unlink(missing_ok=True)
        return row

    with ThreadPoolExecutor(cfg["jobs"]) as pool:
        rows = list(pool.map(job, jobs))
    cgroup = json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-S", "-c", PROBE]))
    print(json.dumps(dict(rows=rows, cpu=cpu(), cgroup=cgroup)))


if __name__ == "__main__":
    main()
