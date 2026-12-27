"""Alternate the relay search with depth-first resynthesis (relay_shallow.cpp) in one container.

The relay never makes a circuit shallower except through ABC flows. The engine starts from the
same front and works on one required depth at a time:

- Depth: while some path is too long, it samples gates on such paths and tries to rebuild each
  one at least one level earlier. It can rebalance the conjunction, split on a late signal
  (Shannon), rebuild a cut as an arrival-balanced sum of products, or use up to three gates over
  any earlier signals. It takes the change with the least added area per path gate fixed.
- Area: gates off the longest paths may use their slack. Random gates are replaced with zero to
  three gates over existing signals. Changes of equal size are kept, so the search moves on.

Both use complete truth tables. A gate only has to match on inputs where it is observable at
some output. Depths are served in proportion to depth ** -depth_bias.

Two optional settings save time on depth steps. A gate that could not be rebuilt earlier is set
aside for the next `depth_memory` steps while its function and level stay the same, unless no
other gate can be rebuilt. A cut is first judged by every `cut_sample`-th word of the tables.

When no gate on the long paths can be rebuilt earlier, an attempt normally ends. With `retries` it
goes on up to that many times: it first rebuilds up to `retry_moves` random gates at any cost, then
takes `retry_walk` area steps that may add up to `uphill` gates each.

Settings are under `shallow` in the batch configuration. `schedule` lists [stage, share] in
order; each stage ends when the container has used that share of `cpu_seconds`. A "cpu" stage
runs the engine of relay_engine.py instead.
"""

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import subprocess
import sys
import time

from harness import relay_engine, relay_guest
from harness.baseline_guest import size
from harness.containers import cpu, read as read_cgroup

ENGINE = "/relay_shallow"
COUNTS = {"pair_factors", "divisors", "outer_factors", "xor_checks", "selectors", "balance_leaves",
          "expand_levels", "cut_leaves", "cubes", "critical_samples", "reach", "cleanup", "patience", "uphill"}
RATES = {"start_probability", "dive_probability", "uphill_probability"}
# Optional counts and the values that switch them off.
OFF = {"depth_memory": 0, "cut_sample": 1, "retries": 0, "retry_moves": 0, "retry_walk": 0}
SCALES = {"exchange_low", "exchange_high", "growth", "depth_bias", "stride"}


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def check(cfg):
    """Validate the `shallow` settings of a batch configuration."""
    own = cfg["shallow"]
    if own.keys() != {"flags", "schedule", "search"} or own["search"].keys() - OFF != COUNTS | RATES | SCALES:
        raise ValueError("unexpected or missing shallow settings")
    if not isinstance(own["flags"], list) or not all(type(x) is str for x in own["flags"]):
        raise ValueError("flags must be compiler flags")
    search = OFF | own["search"]
    if (any(type(search[k]) is not int or search[k] < 0 for k in COUNTS | OFF.keys())
            or any(not 0 <= search[k] <= 1 for k in RATES) or any(not positive(search[k]) for k in SCALES)
            or not 3 <= search["cut_leaves"] <= 16 or not search["cut_sample"]):
        raise ValueError("invalid shallow search settings")
    if not all(isinstance(entry, list) and len(entry) == 2 for entry in own["schedule"]):
        raise ValueError("schedule entries must be [stage, share]")
    shares = [share for _, share in own["schedule"]]
    if (not shares or {stage for stage, _ in own["schedule"]} - {"shallow", "relay", "cpu"} or shares[-1] != 1
            or shares[0] <= 0 or any(a >= b for a, b in zip(shares, shares[1:]))):
        raise ValueError("schedule shares must increase to 1")
    if ("engine" in cfg) != ("cpu" in {stage for stage, _ in own["schedule"]}):
        raise ValueError("a cpu stage and the engine section go together")
    if "engine" in cfg:
        relay_engine.check(cfg["engine"])
    if not all(positive(cfg.get(k)) for k in ("cpu_seconds", "wall_seconds")):
        raise ValueError("the shallow schedule needs positive cpu_seconds and wall_seconds")


def search(binary, out, cfg, seed, depth, starts, seconds, wall):
    """Run the engine for a CPU budget and return [(graph, ands, depth)]."""
    out.mkdir()
    values = dict(OFF | cfg["shallow"]["search"], seed=seed, depth=depth, threads=cfg["jobs"], cpu=seconds, wall=wall)
    done = subprocess.run([str(binary), str(out), *(f"{k}={v}" for k, v in values.items()), "--", *map(str, starts)],
                          check=True, stdout=subprocess.PIPE, text=True)
    front = []
    for line in done.stdout.splitlines():
        level, area, name = line.split()
        path = out / name
        if size(path) != (int(area), int(level)):
            raise ValueError(f"engine misreported {name}")
        front.append((path.read_bytes(), int(area), int(level)))
    return front


def run(cfg, mode, seed, starts, depth, work):
    began = time.monotonic()
    front, stages, counts, logs = [], [], [], []
    sources = defaultdict(Counter)
    for i, (stage, share) in enumerate(cfg["shallow"]["schedule"]):
        until = share * cfg["cpu_seconds"]
        wall = cfg["wall_seconds"] - (time.monotonic() - began)
        if wall <= 0 or cpu() >= until:
            continue
        paths = list(starts)
        for j, (graph, _, _) in enumerate(front):
            paths.append(work / f"front-{i}-{j}.aig")
            paths[-1].write_bytes(graph)
        # Stages draw different random numbers but stay reproducible in the settings of one run.
        # Seeds of neighbouring runs stay apart for schedules below 1000 stages.
        number = 1000 * seed + i
        if stage == "relay":
            found, report = relay_guest.run(dict(cfg, cpu_seconds=until, wall_seconds=wall), mode, number, paths, depth)
            counts += report["counts"]
            for name, values in report["sources"].items():
                sources[name].update(values)
        elif stage == "cpu":
            found, log = relay_engine.search(relay_engine.BINARY, work / f"stage-{i}", cfg["engine"], cfg["jobs"],
                                             number, depth, paths, until - cpu(), wall)
            logs.append(log)
        else:
            found = search(ENGINE, work / f"stage-{i}", cfg, number, depth, paths, until - cpu(), wall)
        for graph in found:
            relay_guest.keep(front, graph)
        stages.append(dict(stage=stage, cpu=cpu(), front=sorted([d, a] for _, a, d in front)))
    report = dict(counts=counts, sources=sources, engine=logs, stages=stages, cpu=cpu(), wall=time.monotonic() - began, cgroup=read_cgroup())
    return front, report


if __name__ == "__main__":
    settings = json.loads(Path(sys.argv[1]).read_bytes())
    result, summary = run(settings, sys.argv[2], int(sys.argv[3]), sorted(Path("/starts").glob("*.aig")),
                          int(sys.argv[4]), Path("/work"))
    summary["front"] = []
    for index, (data, area, level) in enumerate(result):
        Path("/out", f"{index}.aig").write_bytes(data)
        summary["front"].append(dict(file=f"{index}.aig", ands=area, depth=level))
    print(json.dumps(summary))
