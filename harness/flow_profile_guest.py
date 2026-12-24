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
import signal
import subprocess
import sys
import threading

from harness.baseline_guest import cpu, size
from harness.slots import PROBE


def key(graph):
    """Digest of binary AIGER bytes up to the last AND. ABC writes the time in the comment,
    which can follow the ANDs without a line break, so the end has to be counted."""
    _, _, _, latches, outputs, ands = graph[:graph.index(b"\n")].split()[:6]
    end = 0
    for _ in range(1 + int(latches) + int(outputs)):
        end = graph.index(b"\n", end) + 1
    for _ in range(2 * int(ands)):
        while graph[end] & 0x80:
            end += 1
        end += 1
    return hashlib.sha256(graph[:end]).hexdigest()


def execute(command, seconds):
    """CPU seconds of one process and whether it hit the wall limit."""
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    expired = threading.Event()

    def stop():
        expired.set()
        os.kill(process.pid, signal.SIGKILL)

    timer = threading.Timer(seconds, stop)
    timer.start()
    # Only wait4 reaps the child, after the timer is gone, so stop() cannot hit a reused PID.
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
    timer.cancel()
    timer.join()
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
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
