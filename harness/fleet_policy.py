"""Immutable fleet registration and global subscription admission."""
from pathlib import Path
import os
import time
import subprocess
import json

from harness import research as r, codex_quota, slots
from harness.common import read, ROOT
from harness.research import require
from harness.research_runtime import CONFIG

FILE = CONFIG / "fleet.json"


def settings():
    policy = read(FILE)
    cfg = read(r.BATCH)
    q = policy["quota"]
    require(0 < q["inner"] <= q["outer"] and 0 < q["margin"] < q["stop"] <= 100, "invalid quota")
    require(policy["development"]*cfg["duration"] + policy["pairs"]*2*cfg["duration"]
            + read(CONFIG/"plan.json")["outer_seconds"] == policy["max_slot_seconds"], "budget mismatch")
    require(policy["ramp"] == sorted(set(policy["ramp"])) and policy["ramp"][0] == 1
            and sum(map(len, policy["nodes"].values())) == policy["ramp"][-1], "invalid slot ramp")
    profile = read(ROOT / cfg["resources"])
    for cpus in policy["nodes"].values():
        slots.validate_slots(profile, cpus)
    return policy


def session(root, host, slot, order):
    policy = settings()
    require(host in policy["nodes"] and slot in policy["nodes"][host], "unregistered slot")
    cfg, profile = r.load_config(r.BATCH, research_order=order)
    cfg.update(host=host, cpusets=[slot], subscription_stop_percent=policy["quota"]["stop"],
               root=str(root), machines=[dict(host=host, cpusets=[slot], root=str(root))])
    return cfg, profile


def windows(snapshot):
    require(snapshot["ordinaryUsageAllowed"] is True and "primary" in snapshot, "subscription unavailable")
    result = {}
    for name in ("primary", "secondary"):
        if name in snapshot:
            item = snapshot[name]
            span, reset, used = (item[k] for k in ("windowDurationMins", "resetsAt", "usedPercent"))
            require(type(span) is int and span > 0 and type(reset) is int and reset > time.time()
                    and type(used) is int and 0 <= used <= 100, "invalid quota window")
            result[name] = [span,reset]
    return result


def capacity(snapshot, epoch, quota, outstanding):
    return (windows(snapshot) == epoch and all(snapshot[name]["usedPercent"] + outstanding
            + quota["margin"] < quota["stop"] for name in epoch))


def snapshot(root):
    response = codex_quota._read(root, read(r.BATCH))
    require(set(response["rateLimitsByLimitId"]) == {"codex"}, "unregistered subscription limits")
    return codex_quota._snapshot(response)


def guard(root, epoch, reserved):
    q = settings()["quota"]
    entry = dict(time=time.time(), outstanding=reserved, policy=q, allowed=False)
    try:
        entry["snapshot"] = snapshot(root)
        entry["allowed"] = capacity(entry["snapshot"], epoch, q, reserved)
    except Exception as exc:
        entry["failure"] = type(exc).__name__
    with (root/"admission.jsonl").open("a") as f:
        print(json.dumps(entry), file=f, flush=True)
        os.fsync(f.fileno())
    return entry["allowed"]


def available(host, cpus):
    policy = settings()
    require(host == os.environ["AIG_HOST_1"] == os.uname().nodename.split(".")[0], "wrong host")
    profile = read(ROOT / read(r.BATCH)["resources"])
    slots.check_topology(profile, cpus)
    for scope in ("user.slice", "system.slice"):
        allowed = slots._cores((Path("/sys/fs/cgroup")/scope/"cpuset.cpus.effective").read_text().strip())
        require(all(slots._cores(c) <= allowed for c in cpus), "cpuset outside system delegation")
    occupied = set(subprocess.check_output(["ps", "-eo", "comm="], text=True).split())
    if occupied.intersection(policy["exclusive_jobs"].get(host, [])):
        return False
    available_mib = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])//1024
    if available_mib < policy["system_mib"] + profile["memory_mib"]*len(cpus):
        return False
    gpu = slots.gpu_status(timeout=read(r.BATCH)["gpu_query_seconds"])["gpus"][profile["gpus"][0]]
    raw = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits",
                                   "-i", gpu["index"]], timeout=read(r.BATCH)["gpu_query_seconds"])
    return (int(raw)-gpu["memory_used_mib"] >= policy["min_free_mib"][host]
            and gpu["utilization_percent"] < policy["max_gpu_busy"])


def busy(cpus):
    def ticks():
        return {int(k[3:]): list(map(int, fields[:8]))
                for k,*fields in map(str.split,Path("/proc/stat").read_text().splitlines())
                if k.startswith("cpu") and k[3:].isdigit()}
    before = ticks()
    subprocess.run(["vmstat", str(settings()["sample_seconds"]), "2"], stdout=subprocess.DEVNULL, check=True)
    after = ticks()
    loads = {}
    for cpuset in cpus:
        deltas = [[x-y for x,y in zip(after[i],before[i])] for i in slots._cores(cpuset)]
        require(sum(map(sum,deltas)) > 0, "unavailable CPU counters")
        loads[cpuset] = 1 - sum(v[3]+v[4] for v in deltas)/sum(map(sum,deltas))
    return loads


def pair_order(n, reverse):
    order = ["origin","current"]
    return order[::-1] if (n+reverse)%2 else order


def ramp(policy, successes):
    return max(n for n in policy["ramp"] if n==1 or successes >= policy["ramp"][policy["ramp"].index(n)-1])
