#!/usr/bin/env python3
"""Search for circuits of /task/function.py, without a model. Every circuit found is correct.

It compiles the function into many starting circuits, then improves them with random ABC flows and exact local
rewriting, and keeps every useful trade-off between size and depth. The current results are always in the --out
directory, one file per point, named by depth and number of ANDs, so the search may be stopped at any time.
Compiling the starting circuits needs up to about 6200 MiB of RAM for some functions, and the search itself little; ask
for it with the mem parameter of the shell tool. A longer search, another seed or better starting circuits can each give smaller results.
"""

import argparse
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import types

KIT, TASK = Path(__file__).resolve().parent, Path("/task")
sys.path.insert(0, str(KIT))


def cpu():
    """CPU seconds of the whole container."""
    old = Path("/sys/fs/cgroup/cpuacct/cpuacct.usage")
    if old.exists():
        return int(old.read_text()) / 1e9
    return int(Path("/sys/fs/cgroup/cpu.stat").read_text().split()[1]) / 1e6


def compiled(case):
    """Starting circuits made from the source of the function, kept for the next search."""
    from harness.function_aig import compile_case
    done = Path("/tmp/search-starts")
    if not done.exists():
        f = runpy.run_path(str(TASK / "function.py"))["f"]
        values = [f(x) for x in reversed(range(1 << case["inputs"]))]
        truth = b"".join(bytes(48 + (v >> bit & 1) for v in values) + b"\n" for bit in range(case["outputs"]))
        folder = Path(tempfile.mkdtemp(dir="/tmp")) / "starts"
        compile_case(TASK, truth, json.loads((KIT / "function.json").read_text()), folder)
        try:
            folder.rename(done)
        except OSError:
            return folder  # Another search was faster.
    return done


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="directory for the results")
    parser.add_argument("--seconds", type=float, required=True,
                        help="CPU seconds of the container to use in total; other work running meanwhile counts too")
    parser.add_argument("--jobs", type=int, required=True,
                        help="parallel workers; set the cpus parameter of the shell tool, not of this program, to the same number")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--start", type=Path, nargs="+", default=[], metavar="AIG",
                        help="correct binary AIGER circuits of yours to improve, in addition to the compiled ones")
    parser.add_argument("--only-start", action="store_true", help="do not use the compiled starting circuits")
    args = parser.parse_args()
    if args.jobs < 1 or args.seconds <= 0 or args.only_start and not args.start:
        parser.error("--jobs and --seconds must be positive, and --only-start needs --start")
    base, case, cfg = cpu(), json.loads((TASK / "case.json").read_text()), json.loads((KIT / "search.json").read_text())
    # The search only needs these two readings of its container.
    sys.modules["harness.containers"] = types.SimpleNamespace(cpu=lambda: cpu() - base, read=lambda: None)
    from harness import relay_guest, relay_native
    native, path = relay_native.Native, Path
    relay_native.Native = lambda _: native(KIT / "native.so")
    work = tempfile.mkdtemp(prefix="search-", dir="/tmp")
    relay_guest.Path = lambda *parts: path(*(str(part).replace("/work", work, 1) for part in parts))
    keep, best = relay_guest.keep, []
    args.out.mkdir(parents=True, exist_ok=True)
    mine = set()

    def save(front, graph):
        """Runs under the lock of the search, or before its workers start. Each stage begins with an empty front."""
        if not keep(front, graph):
            return False
        if not keep(best, graph):
            return True
        names = {f"depth{depth:02d}-ands{ands:05d}.aig": data for data, ands, depth in best if depth <= case["depth"]}
        for name in names.keys() - mine:
            (args.out / f".{name}").write_bytes(names[name])
            os.replace(args.out / f".{name}", args.out / name)
        for name in mine - names.keys():
            (args.out / name).unlink(missing_ok=True)
        mine.clear()
        mine.update(names)
        return True

    relay_guest.keep = save
    share = cfg["abc_workers"] / cfg["jobs"]
    cfg |= dict(jobs=args.jobs, abc_workers=min(max(1, round(share * args.jobs)), max(1, args.jobs - 1)),
                cpu_seconds=args.seconds, wall_seconds=float("inf"))
    starts = [*args.start, *([] if args.only_start else sorted(compiled(case).glob("*.aig")))]
    if "shallow" in cfg:  # Alternate with the engine for low depths.
        from harness import relay_shallow
        relay_shallow.ENGINE = KIT / "shallow"
        front, report = relay_shallow.run(cfg, cfg["mode"], args.seed, starts, case["depth"], path(work))
    else:
        front, report = relay_guest.run(cfg, cfg["mode"], args.seed, starts, case["depth"])
    print(f"used {report['cpu']:.0f} CPU seconds in {report['wall']:.0f} s")
    for _, ands, depth in sorted(front, key=lambda graph: graph[2]):
        print(f"depth {depth}: {ands} ANDs")


if __name__ == "__main__":
    main()
