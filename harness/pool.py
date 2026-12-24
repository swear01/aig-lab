"""One set of CPUs shared by a fixed number of searches. The kernel places the threads.

A pool file requires every key; there are no defaults:
  purpose        what the pool is for
  cpus           CPUs that any search may use, as whole cores
  forbidden      CPUs that must stay out: quarantined or kept for others ("" for none)
  jobs           searches running at once
  memory_mib     limit for the sum of the containers' memory limits
  host_free_mib  memory that must remain available even if every container reaches its limit
"""

from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import json
from pathlib import Path

from harness import slots

KEYS = {"purpose", "cpus", "forbidden", "jobs", "memory_mib", "host_free_mib"}
MEMINFO = Path("/proc/meminfo")


def load(path, profile):
    pool = json.loads(Path(path).read_bytes())
    if not isinstance(pool, dict) or pool.keys() != KEYS or not all(isinstance(pool[k], str)
                                                                    for k in ("purpose", "forbidden")):
        raise ValueError(f"pool requires exactly {sorted(KEYS)}")
    if any(type(pool[k]) is not int or pool[k] <= 0 for k in ("jobs", "memory_mib", "host_free_mib")):
        raise ValueError("pool jobs and memory must be positive integers")
    cores = slots.cores(pool["cpus"])
    if pool["forbidden"] and cores & slots.cores(pool["forbidden"]):
        raise ValueError("pool contains forbidden CPUs")
    if len(cores) < profile["cpus"]:
        raise ValueError("pool is smaller than one search")
    if pool["jobs"] * profile["memory_mib"] > pool["memory_mib"]:
        raise ValueError("container memory limits exceed the pool")
    return pool


def check_host(pool):
    """Compare the pool with this machine just before the first search."""
    cores = slots.cores(pool["cpus"])
    if not cores <= slots.online():
        raise ValueError("pool contains offline CPUs")
    slots.check_whole_cores(pool["cpus"])
    free = next(int(row.split()[1]) for row in MEMINFO.read_text().splitlines() if row.startswith("MemAvailable:"))
    if free // 1024 - pool["memory_mib"] < pool["host_free_mib"]:
        raise ValueError(f"{free // 1024} MiB available cannot hold the pool and keep {pool['host_free_mib']} MiB free")


def interleave(items, versions):
    """Put the versions of each item side by side and alternate which one starts first."""
    return [(version, item) for i, item in enumerate(items) for version in (versions if i % 2 == 0 else versions[::-1])]


def run(jobs, work, items):
    """Start items in order as places free up. After a failure, start nothing new."""
    with ThreadPoolExecutor(jobs) as executor:
        futures = [executor.submit(work, item) for item in items]
        wait(futures, return_when=FIRST_EXCEPTION)
        for future in futures:
            if future.done() and not future.cancelled() and future.exception():
                executor.shutdown(cancel_futures=True)
                future.result()
    return [future.result() for future in futures]


def throughput(reports, seconds, cpus):
    """Dispatch time only: compiling and the start-up of the batch are excluded."""
    used = sum(r["cpu"] for r in reports)
    return dict(runs=len(reports), seconds=seconds, runs_per_hour=len(reports) * 3600 / seconds, cpus=cpus,
                cpu_seconds=used, utilization=used / seconds / cpus)
