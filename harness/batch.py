"""Dispatch a development batch with inline infrastructure checks, or resume its unfinished runs."""

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import multiprocessing
import os
from pathlib import Path

from bench import resources, run
from harness import audit, codex_quota, cpu_host, driver, flash_capacity, flash_pool, preflight, resume, slots, smoke
from harness.common import ROOT, assignments, dump, host_config, label, load_config


def dispatch(root, batch, truth_dir, completed=()):
    if "scheduling" not in batch:
        return schedule(root, batch, truth_dir, completed, batch["cpusets"], None)
    profile, raw = resources.load(ROOT / batch["resources"])
    if run.digest(raw) != batch["source"][batch["resources"]]:
        raise ValueError("resource profile changed before admission")
    with flash_pool.pool(root, batch, profile) as endpoint:
        capacity = flash_capacity.admission(batch, profile)
        dump(root / "admission.json", capacity)
        agents = [batch["scheduling"]["idle_cpuset"]] * capacity["agents"]
        schedule(root, batch, truth_dir, completed, agents, endpoint)


def schedule(root, batch, truth_dir, completed, agents, endpoint):
    done = dict(completed)
    work = assignments(batch)
    pending = deque(pair for name, pair in work.items() if name not in done)
    guard = batch.get("host_guard", {})
    free = deque(agents)
    active = {}
    halted = False
    first = {name: alias for alias, name in batch["smoke"]["first"].items()}
    if first.keys() <= done.keys() and (root / "smoke-passed.json").exists():
        first.clear()  # Resuming after a pass must not replace a newer host check.

    def record(**extra):
        dump(root / "progress.json", dict(done=done, active=list(active.values()),
             pending=len(pending), halted=halted, **extra))

    drain = False
    checked = {}
    for name, alias in first.items():
        if name not in done:
            continue
        if done[name] not in ("auto", "timeout"):
            halted = True
            record()
            raise RuntimeError(f"resume halted: {name} has status {done[name]}")
        checked[alias] = smoke.check_run(root, batch, alias)
    record()  # A resume may have nothing left to run.
    options = {"mp_context": multiprocessing.get_context("spawn")} if endpoint else {}
    with ProcessPoolExecutor(max_workers=len(free), **options) as pool:
        while active or (pending and not halted):
            while pending and free and not halted:
                if "host_guard" in batch and (drain or cpu_host.quiet(batch)):
                    drain = True
                    if not active:
                        record(backup_pause=True)
                        return "backup_pause"
                    break
                if "subscription_stop_percent" in batch and not codex_quota.record(root, batch):
                    record(awaiting_quota_review=True)
                    return "quota_review"
                if "overcommit" in guard and not cpu_host.admit(guard):
                    if active:
                        break
                    record(memory_pause=True)
                    return "memory_pause"
                key, case = pending.popleft()
                cpuset = free.popleft()
                args = (root, key, case, cpuset, truth_dir)
                future = pool.submit(driver.execute, *args, endpoint) if endpoint else pool.submit(driver.execute, *args)
                active[future] = (label(batch, key, case), cpuset)
            record()
            for future in wait(active, return_when=FIRST_COMPLETED).done:
                name, cpuset = active.pop(future)
                free.append(cpuset)
                try:
                    status = future.result()
                    if (status == "infrastructure_error" and "overcommit" in guard
                            and resume.retry_pressure(root, batch, name, done)):
                        pending.appendleft(work[name])
                        print(name, "memory pressure: set aside and requeued", flush=True)
                        continue
                    if name in first and status in ("auto", "timeout"):
                        alias = first[name]
                        checked[alias] = smoke.check_run(root, batch, alias)
                except Exception as error:
                    status = "infrastructure_error"
                    (root / name).mkdir(exist_ok=True)
                    with (root / name / "infra_error").open("a") as log:
                        log.write(repr(error)[:500] + "\n")
                done[name] = status
                if status not in ("auto", "timeout"):
                    halted = True
                print(name, status, flush=True)
            record()
            if not halted and first and len(checked) == len(first):
                try:
                    smoke.publish(root, batch, checked)
                except Exception:
                    halted = True
                    record()
                    raise
                first.clear()
    if halted:
        raise RuntimeError("dispatch halted, see private run records")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path, help="reviewed cases.jsonl and cases/ parent")
    parser.add_argument("--manifest", required=True, type=Path, help="tool image manifest")
    parser.add_argument("--continue-from", type=Path, help="drained CPU batch at the previous memory limit")
    parser.add_argument("--truth-dir", required=True, type=Path)
    parser.add_argument("--references", required=True, type=Path,
                        help="private reference areas from harness.refs")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--out", type=Path)
    target.add_argument("--resume", type=Path, help="existing output of an interrupted batch")
    args = parser.parse_args()
    os.umask(0o077)
    args.out = (args.resume or args.out).resolve()
    args.truth_dir = args.truth_dir.resolve()
    args.references = args.references.resolve()
    if Path("/var/tmp/aig-lab/refs") != args.references.parent:
        parser.error("reference areas must come from /var/tmp/aig-lab/refs/")
    if args.out.parent != Path("/var/tmp/aig-lab"):
        parser.error("use a new directory under /var/tmp/aig-lab/")
    cfg, profile = load_config(args.config)
    preflight.check_interpreter(cfg)
    cfg = host_config(cfg)
    if args.continue_from:
        args.continue_from = args.continue_from.resolve()
        if ("overcommit" not in cfg.get("host_guard", {}) or args.continue_from.parent != args.out.parent
                or args.continue_from == args.out):
            parser.error("expected another private CPU batch for --continue-from")
    if args.out != Path(cfg["root"].replace("<batch>", args.out.name)):
        parser.error("output path disagrees with machine configuration")
    if "cpu_layout" in cfg:
        slots.check_topology(profile, cfg["cpusets"], cfg["cpu_layout"])
        if not os.sched_getaffinity(0) <= slots._cores(cfg["cpu_layout"]["reserve_cpus"]):
            parser.error("pin the CPU host dispatcher to its reserved cores")
        if cpu_host.quiet(cfg):
            print("Backup window. Retry later.")
            return os.EX_TEMPFAIL
        guard = cfg["host_guard"]
        if "overcommit" in guard:
            if not cpu_host.admit(guard):
                print("CPU host below admission threshold. Retry later.")
                return os.EX_TEMPFAIL
        else:
            cpu_host.memory(guard, guard["pool_mib"])
    else:
        slots.check_topology(profile, cfg["cpusets"])
    if not args.resume:
        args.out.mkdir(mode=0o700, parents=True)
    elif not (args.out / "batch.json").is_file():
        parser.error("nothing to resume: no batch.json")
    with slots.batch_lock(args.out, "dispatch"):
        if args.resume:
            batch, digest = resume.verify_batch(args, cfg)
            # A dead dispatcher can leave workers that still write into their run dirs.
            with slots.batch_lock(args.out, "workers"):
                done = resume.set_aside(args.out, batch, digest)
            result = dispatch(args.out, batch, args.truth_dir, done)
        else:
            result = dispatch(args.out, preflight.prepare(args, cfg, profile), args.truth_dir)
        if result == "memory_pause":
            print("CPU host below admission threshold. Resume after memory recovers.")
            return os.EX_TEMPFAIL
        if result == "backup_pause":
            print("Drained for backup. Resume after the maintenance window.")
            return os.EX_TEMPFAIL
        if result == "quota_review":
            print("Codex quota pause. Check codex-quota.jsonl before --resume. Audit after completion.")
            return os.EX_TEMPFAIL
    return audit.export(args.out, audit.audit(args.out, args.truth_dir))


if __name__ == "__main__":
    raise SystemExit(main())
