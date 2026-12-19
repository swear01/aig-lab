"""Run only the configured smoke case, or a separate development batch after a verified smoke."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import os
from pathlib import Path

from bench import run
from harness import audit, driver, preflight, slots
from harness.common import dump, fingerprint, host_config, label, load_config, read


def require_smoke(root, truth_dir, config, cfg, references):
    batch = read(root / "batch.json")
    if (batch["mode"] != "smoke" or batch["order"] != [cfg["smoke_case"]]
            or batch["source"] != fingerprint(config, cfg)
            or batch["reference_areas"]["sha256"] != run.digest(references.read_bytes())
            or any(k not in batch or batch[k] != v for k, v in cfg.items() if k != "order")):
        raise ValueError("smoke does not cover the current configuration")
    rows = audit.audit(root, truth_dir)
    if len(rows) != len(cfg["models"]) or any(row["state"] != "verified" for row in rows):
        raise ValueError("smoke verification failed")


def dispatch(root, batch, truth_dir):
    pending = deque((k, case) for case in batch["order"] for k in batch["models"])
    free = deque(batch["cpusets"])
    active, done = {}, {}
    halted = False

    def record():
        dump(root / "progress.json", dict(done=done, active=list(active.values()),
             pending=len(pending), halted=halted))

    with ProcessPoolExecutor(max_workers=len(free)) as pool:
        while active or (pending and not halted):
            while pending and free and not halted:
                key, case = pending.popleft()
                cpuset = free.popleft()
                future = pool.submit(driver.execute, root, key, case, cpuset, truth_dir)
                active[future] = (label(batch, key, case), cpuset)
            record()
            for future in wait(active, return_when=FIRST_COMPLETED).done:
                name, cpuset = active.pop(future)
                free.append(cpuset)
                status = future.result()
                done[name] = status
                if status not in ("auto", "timeout"):
                    halted = True
                print(name, status, flush=True)
            record()
    if halted:
        raise RuntimeError("dispatch halted, see private run records")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path, help="reviewed cases.jsonl and cases/ parent")
    parser.add_argument("--manifest", required=True, type=Path, help="tool image manifest")
    parser.add_argument("--truth-dir", required=True, type=Path)
    parser.add_argument("--references", required=True, type=Path,
                        help="private reference areas from harness.refs")
    parser.add_argument("--out", required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--smoke", action="store_true")
    group.add_argument("--after-smoke", type=Path, help="previous smoke output for this configuration")
    args = parser.parse_args()
    os.umask(0o077)
    args.out = args.out.resolve()
    args.truth_dir = args.truth_dir.resolve()
    args.references = args.references.resolve()
    if Path("/var/tmp/aig-lab/refs") != args.references.parent:
        parser.error("reference areas must come from /var/tmp/aig-lab/refs/")
    if args.out.parent != Path("/var/tmp/aig-lab"):
        parser.error("use a new directory under /var/tmp/aig-lab/")
    cfg, profile = load_config(args.config)
    cfg = host_config(cfg)
    if args.out != Path(cfg["root"].replace("<batch>", args.out.name)):
        parser.error("output path disagrees with machine configuration")
    slots.check_topology(profile, cfg["cpusets"])
    if args.after_smoke:
        require_smoke(args.after_smoke, args.truth_dir, args.config, cfg, args.references)
    args.out.mkdir(mode=0o700, parents=True)
    batch = preflight.prepare(args, cfg, profile)
    dispatch(args.out, batch, args.truth_dir)
    return audit.export(args.out, audit.audit(args.out, args.truth_dir))


if __name__ == "__main__":
    raise SystemExit(main())
