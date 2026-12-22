"""Replay a synthetic load against a running broker. No model is called.

A scenario is {"image": NAME, "tasks": [[{"think": s, "cpu": s, "procs": n, "mem_mib": m}, ...], ...]}.
The image needs python3.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import time

from .client import Client

BURN = """
import os, sys, time
cpu, procs, mib = float(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
hold = b"x" * (mib << 20)
for _ in range(procs - 1):
    if os.fork() == 0:
        break
while time.process_time() < cpu / procs:
    pass
try:
    while True:
        os.wait()
except ChildProcessError:
    pass
"""


def play(client, image, task, steps):
    client.call("POST", "/tasks", id=task, image=image)
    calls = []
    try:
        for number, step in enumerate(steps):
            client.call("POST", f"/tasks/{task}/usage", active=True)
            time.sleep(step["think"])
            client.call("POST", f"/tasks/{task}/usage", active=False)
            argv = ["python3", "-c", BURN, str(step["cpu"]), str(step["procs"]), str(step["mem_mib"])]
            start = time.monotonic()
            out = client.run(task, str(number), argv)
            calls.append(dict(state=out["state"], exit=out["exit"], wall=time.monotonic() - start, **step))
    finally:
        end = client.call("POST", f"/tasks/{task}/finish")
    return dict(task=end, calls=calls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--scenario", required=True, type=Path)
    parser.add_argument("--agents", required=True, type=int)
    parser.add_argument("--prefix", required=True, help="unique per replay; becomes part of each task id")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    scenario, client = json.loads(args.scenario.read_text()), Client(args.socket)
    if any(step["procs"] < 1 for steps in scenario["tasks"] for step in steps):
        parser.error("every step needs at least one process")
    start = time.monotonic()
    with ThreadPoolExecutor(args.agents) as pool:
        runs = list(pool.map(lambda item: play(client, scenario["image"], f"{args.prefix}-{item[0]}", item[1]),
                             enumerate(scenario["tasks"])))
    wall = time.monotonic() - start
    calls = [call for run in runs for call in run["calls"]]
    slow = sorted(call["wall"] - call["cpu"] / call["procs"] for call in calls)
    summary = dict(agents=args.agents, tasks=len(runs), wall_seconds=wall, tasks_per_hour=3600 * len(runs) / wall,
                   failed_calls=sum(call["state"] != "done" or call["exit"] != 0 for call in calls),
                   overhead_median=statistics.median(slow) if slow else None,
                   overhead_p95=slow[int(0.95 * (len(slow) - 1))] if slow else None,
                   cpu_asked=sum(call["cpu"] for call in calls), cpu_measured=sum(run["task"]["cpu_seconds"] for run in runs),
                   queue_seconds=sum(run["task"]["queue_seconds"] for run in runs),
                   oom_kills=sum(run["task"]["oom_kills"] for run in runs))
    args.out.write_text(json.dumps(dict(summary=summary, runs=runs), indent=1) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
