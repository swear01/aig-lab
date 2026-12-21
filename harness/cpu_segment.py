"""Replay the completed portion of a drained CPU batch with its own pinned verifier."""

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from bench import run
from harness import audit, slots
from harness.common import ROOT, dump, fingerprint, label, load_config, read


def replay(out, truth_dir, target):
    """Runs in a fresh interpreter with the legacy worktree first on the import path."""
    audit.check(ROOT == Path.cwd(), "wrong verifier worktree")
    batch = read(out / "batch.json")
    segment = read(target / "segment.json")
    config = ROOT / batch["config"]
    cfg, profile = load_config(config)
    audit.check(fingerprint(config, cfg) == batch["source"], "frozen sources differ from pinned tree")
    for field in cfg.keys() - {"machines"}:
        audit.check(cfg[field] == batch[field], f"batch differs from pinned {field}")
    audit.verify_hash(out, "cases.jsonl", batch["cases_sha256"])
    cases = list(map(json.loads, (out / "cases.jsonl").read_text().splitlines()))
    audit.check([c["id"] for c in cases] == batch["order"], "case list mismatch")
    audit.check(len({c["truth_sha256"] for c in cases}) == len(cases), "duplicate truth")
    audit.resume_history(out, batch)
    rows = []
    for case in cases:
        prompts = set()
        for alias, model in batch["models"].items():
            name = label(batch, alias, case["id"])
            if name not in segment["completed"]:
                continue
            folder = out / name
            audit.verify_hash(out, f"{name}/run.json", segment["completed"][name])
            truth = run.read_file(truth_dir / (case["id"] + ".truth"), run.MAX_TRUTH)
            metrics = audit.audit_run(folder, batch, case, truth, alias)
            prompts.add(metrics["prompt_sha256"])
            audit.check(len(prompts) == 1, "inconsistent prompt across models")
            metrics["memory_mib"] = profile["memory_mib"]
            rows.append(dict(label=name, case=case["id"], model=model["model"], effort=model["effort"],
                             state="verified", **audit.retry_counts(folder), **audit.memory_counts(folder), **metrics))
    audit.check(len(rows) == len(segment["completed"]), "segment label mismatch")
    with redirect_stdout(io.StringIO()):
        audit.check(audit.export(target, rows) == 0, "segment export failed")
    summary = read(target / "summary.json")
    summary.update(partial=True, segment_planned=len(rows), planned=segment["planned"], memory_mib=profile["memory_mib"])
    dump(target / "summary.json", summary)
    report = target / "summary.md"
    title = f"部分稽核，原批次共 {segment['planned']} 組，本段 {len(rows)} 組，每槽 {profile['memory_mib']} MiB。"
    report.write_text(title + "\n\n" + report.read_text())
    print(title)


def segment_audit(out, truth_dir, pinned):
    from harness import cpu_rollover
    from harness.common import CPU_BATCH

    def git(*args):
        return subprocess.check_output(["git", "-C", str(pinned), *args], text=True).strip()

    with slots.batch_lock(out, "dispatch"), slots.batch_lock(out, "workers"):
        batch = read(out / "batch.json")
        audit.check(batch["config"] == CPU_BATCH and batch["id"] == out.name and batch["gpu"] == "none"
                    and "overcommit" not in batch["host_guard"], "expected the original CPU batch")
        audit.check(git("rev-parse", "--show-toplevel") == str(pinned)
                    and git("rev-parse", "HEAD") == batch["harness_commit"] and not git("status", "--porcelain"),
                    "expected clean pinned worktree")
        digest = run.digest((out / "batch.json").read_bytes())
        audit.check(read(out / "checks.json")["batch"] == digest, "invalid batch preflight")
        completed = cpu_rollover.completed(out, batch)
        progress = read(out / "progress.json")
        audit.check(all(name in completed for name, _ in progress["active"]), "unfinished active label")
        planned = len(batch["order"]) * len(batch["models"])
        audit.check(0 < len(completed) < planned, "expected a partial batch")
        target = out / "segment-audit"
        audit.check(not target.exists(), "segment audit already exists")
        with tempfile.TemporaryDirectory(dir=out, prefix=".segment-") as work:
            stage = Path(work)
            shutil.copyfile(out / "batch.json", stage / "batch.json")
            dump(stage / "segment.json", dict(batch=out.name, partial=True, planned=planned, completed=completed,
                 batch_sha256=digest, progress_sha256=run.digest((out / "progress.json").read_bytes())))
            # Only this entry point comes from the successor. Verifier imports resolve in the old tree.
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import sys,runpy,pathlib; sys.path.insert(0, '.'); "
                            "runpy.run_path(sys.argv[1])['replay'](*map(pathlib.Path,sys.argv[2:]))",
                            str(Path(__file__).resolve()), str(out), str(truth_dir), str(stage)], cwd=pinned, check=True)
            stage.rename(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("out", "truth-dir", "pinned-root"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    out = args.out.resolve()
    if out.parent != Path("/var/tmp/aig-lab"):
        parser.error("use the original private batch directory")
    segment_audit(out, args.truth_dir.resolve(), args.pinned_root.resolve())


if __name__ == "__main__":
    main()
