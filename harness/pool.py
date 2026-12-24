"""One set of CPUs shared by a fixed number of searches. The kernel places the threads.

Several batches, also from different checkouts, can use one pool at the same time.

A pool file requires every key; there are no defaults:
  purpose        what the pool is for
  cpus           CPUs that any search may use, as whole cores
  forbidden      CPUs that must stay out: quarantined or kept for others ("" for none)
  jobs           searches running at once on this host, over all batches that use this pool
  memory_mib     limit for the sum of the containers' memory limits
  host_free_mib  memory that must remain available even if every container reaches its limit
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from threading import Event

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


def check_host(pool, first):
    """Compare the pool with this machine. The first batch claims the memory for all that join later."""
    cores = slots.cores(pool["cpus"])
    if not cores <= slots.online():
        raise ValueError("pool contains offline CPUs")
    slots.check_whole_cores(pool["cpus"])
    if not first:
        return
    free = next(int(row.split()[1]) for row in MEMINFO.read_text().splitlines() if row.startswith("MemAvailable:"))
    if free // 1024 - pool["memory_mib"] < pool["host_free_mib"]:
        raise ValueError(f"{free // 1024} MiB available cannot hold the pool and keep {pool['host_free_mib']} MiB free")


def interleave(items, versions):
    """Put the versions of each item side by side and alternate which one starts first."""
    return [(version, item) for i, item in enumerate(items) for version in (versions if i % 2 == 0 else versions[::-1])]


def owner(pool):
    return hashlib.sha256(json.dumps(pool, sort_keys=True).encode()).hexdigest()


@contextmanager
def share(pool):
    """Join the pool. Batches from any checkout may join with an identical pool file."""
    with slots.share_cpus(slots.cores(pool["cpus"]), owner(pool)) as first:
        check_host(pool, first)
        yield


def run(pool, work, items):
    """Start items in order, each when the host has a free place in the pool. After a failure, start nothing new."""
    failed = Event()

    def place(fd, item):
        try:
            return work(item)
        except BaseException:
            failed.set()
            raise
        finally:
            os.close(fd)

    futures = []
    with ThreadPoolExecutor(pool["jobs"]) as executor:
        for item in items:
            fd = slots.take_place(owner(pool), pool["jobs"])
            if failed.is_set():
                os.close(fd)
                break
            futures.append(executor.submit(place, fd, item))
    return [future.result() for future in futures]


def throughput(reports, seconds, cpus):
    """Dispatch time only: compiling and the start-up of the batch are excluded."""
    used = sum(r["cpu"] for r in reports)
    return dict(runs=len(reports), seconds=seconds, runs_per_hour=len(reports) * 3600 / seconds, cpus=cpus,
                cpu_seconds=used, utilization=used / seconds / cpus)
