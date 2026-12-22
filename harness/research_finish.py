"""Operator-only extension for a frozen stream's remaining sealed evaluations."""

import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import traceback

# Run this reviewed file by absolute path from the original registered checkout.
# All experiment imports, including the worker and verifier, stay on the original pin.
if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from harness import research as r
from harness.research import require


def operator_revision():
    repo = Path(__file__).resolve().parents[1]

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])

    revision = git("rev-parse", "HEAD").decode().strip()
    require(not git("status", "--porcelain") and
            git("show", "HEAD:harness/research_finish.py") == Path(__file__).read_bytes(),
            "unverified operator checkout")
    git("merge-base", "--is-ancestor", revision, "origin/main")
    return revision


def authorize(reg, history, cfg, stage, args, revision):
    require("generator" in reg and len(history["reviews"]) == reg["plan"]["iterations"]
            and stage and stage["name"] == args.stage and history.get("ready"),
            "expected a prepared stage after final review")
    schedule = list(r.schedule(reg, history))
    remaining = schedule[len(history["stages"]):]
    require(remaining and all(x["role"] == "inner" and x["split"] == "heldout" for x in remaining),
            "only remaining sealed pairs are eligible")
    start = next((i for i, x in enumerate(schedule) if x["name"] == args.start), None)
    require(start is not None and start <= len(history["stages"]) and
            not any(x["panel"] == schedule[start]["panel"] for x in schedule[:start] if "panel" in x)
            and all(x["split"] == "heldout" for x in schedule[start:])
            and sum(len(x["order"]) for x in schedule[start:]) == args.runs, "invalid extension scope")
    limit = reg["plan"]["stream"]["max_slot_seconds"]
    require(sum(x["cost"]["budget_seconds"] for x in history["stages"])
            + cfg["duration"] * sum(len(x["order"]) for x in remaining) <= limit, "budget exceeded")
    require(cfg["subscription_stop_percent"] < args.stop_percent <= 100
            and cfg["models"]["astra"]["billing"] == "subscription", "invalid subscription extension")
    grant = dict(study=reg["fixed"], operator_commit=revision, original_commit=reg["pin"]["revision"],
                 start=args.start, runs=args.runs, registered_percent=cfg["subscription_stop_percent"],
                 subscription_stop_percent=args.stop_percent, reason=args.reason)
    require(args.reason.strip() and all(x.get("extension") == grant for x in history["stages"][start:]),
            "missing or inconsistent extension")
    return grant


def finish(root, args, revision):
    reg, history, cfg, _ = r.validate(root)
    stage = r.pending(reg, history)
    grant = authorize(reg, history, cfg, stage, args, revision)
    folder, batch = r.verify_stage(root, reg, cfg, stage, history["ready"])
    require(not (root / "analysis-lock.json").exists() and batch["billing"]["astra"]["effective"] == "subscription"
            and list(batch["models"]) == ["astra"] and len(batch["cpusets"]) == 1
            and os.sched_getaffinity(0) == r.slots._cores(batch["cpusets"][0]), "invalid execution context")
    r.slots.check_topology(r.read(r.ROOT / batch["resources"]), batch["cpusets"])
    receipt = folder / "subscription-extension.json"
    if receipt.exists():
        require(r.read(receipt) == grant, "changed extension")
    else:
        require(not any((folder / name).exists() for name in ("progress.json", "codex-quota.jsonl")),
                "cannot change admission during a stage")
        r.dump(receipt, grant)

    truth = r.partition(root, reg, stage) / "truth"
    with r.slots.batch_lock(folder, "workers"):
        done = (r.resume.set_aside(folder, batch, r.sha(folder / "batch.json"))
                if (folder / "progress.json").exists() else {})
    # Only admission uses this copy. Workers read the original, hashed batch.json.
    admission = dict(batch, subscription_stop_percent=args.stop_percent)
    if r.dispatcher.dispatch(folder, admission, truth, done) == "quota_review":
        return os.EX_TEMPFAIL
    r.codex_quota.record(folder, admission)
    rows = r.audit.audit(folder, truth)
    require(r.audit.export(folder, rows) == 0 and len(rows) == len(r.assignments(batch)), "incomplete audit")
    require(r.read(receipt) == grant, "changed extension")
    history["stages"].append(dict(stage=stage, checks=history.pop("ready"), extension=grant,
        usage=r.sha(folder / "usage.json"), quota=r.sha(folder / "codex-quota.jsonl"),
        runs={row["label"]: r.sha(folder / row["label"] / "run.json") for row in rows},
        cost=r.cost(folder, batch, rows)))
    r.dump(root / "history.json", history)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--runs", type=int, required=True)
    parser.add_argument("--stop-percent", type=int, required=True)
    parser.add_argument("--reason", required=True)
    args = parser.parse_args()
    root = args.root
    os.umask(0o077)
    require(root.parent == r.PRIVATE and root.resolve() == root and root.name.isascii()
            and all(c.isalnum() or c in "-_" for c in root.name)
            and root.is_dir() and root.stat().st_uid == os.getuid() and not root.stat().st_mode & 0o077,
            "private operator access required")
    with r.slots.batch_lock(root, "dispatch"), (root / "finish.log").open("a") as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                status = finish(root, args, operator_revision())
            except Exception:
                traceback.print_exc()
                status = 1
    print({None: "Stage complete", os.EX_TEMPFAIL: "Quota pause"}.get(status, "Stopped; see private log"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
