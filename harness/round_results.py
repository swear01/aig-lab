"""Publish a private report only after every assignment in the round has passed audit."""

from collections import Counter, defaultdict
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


# Export only audit metrics and provenance. Lease credentials and client diagnostics stay out.
FIELDS = (
    "round", "commit", "version", "submission_policy", "alias", "case", "model", "effort", "state", "host", "cpu_model",
    "cpuset", "slot_type", "mode", "gpu", "memory_mib", "host_min_available_mib", "batch", "label",
    "task_sha256", "prompt_sha256", "run_sha256", "stop", "passed", "ands", "depth", "first_seconds",
    "best_seconds", "seconds", "calls", "valid", "token_status", "total", "input", "output", "reasoning",
)
GROUP = ("model", "mode", "gpu", "slot_type", "memory_mib")


def _groups(rows, summary):
    groups = defaultdict(list)
    models = {}
    for row in rows:
        if (row["state"] != "verified" or type(row["passed"]) is not bool
                or any(row[k] != summary[k] for k in ("round", "commit", "version"))
                or models.setdefault(row["alias"], row["model"]) != row["model"]):
            raise ValueError("inconsistent round audit")
        if (not all(isinstance(row.get(k), str) and row[k] for k in ("model", "host", "cpu_model", "cpuset"))
                or (row["mode"], row["gpu"]) not in {("cpu", "none"), ("gpu", "shared")}
                or row["slot_type"] not in ("P", "E")
                or type(row["memory_mib"]) is not int or row["memory_mib"] <= 0):
            raise ValueError("invalid round resource evidence")
        groups[tuple(row[k] for k in GROUP)].append(row)
    for key, runs in sorted(groups.items()):
        passed = sum(r["passed"] for r in runs)
        yield dict(zip(GROUP, key), verified=len(runs), passed=passed, target_rate=passed / len(runs),
                   hosts=dict(Counter(r["host"] for r in runs)))


def _report(summary):
    lines = [
        f"# 第 {summary['round']} 輪 · {summary['version']} · `{summary['commit']}`",
        "",
        f"已稽核 {summary['verified']} / {summary['planned']} 組。"
        f"另有 {summary['failed_attempts']} 次未完成的嘗試，不計分。",
        "",
        "| 模型 | 模式 | 核心 | 記憶體 MiB | 達標 / 稽核 | 達標率 |",
        "|---|---|---|---:|---:|---:|",
    ]
    for g in summary["groups"]:
        lines.append(f"| {g['model']} | {g['mode'].upper()} | {g['slot_type']} | {g['memory_mib']} "
                     f"| {g['passed']} / {g['verified']} | {g['target_rate']:.1%} |")
    return "\n".join(lines) + "\n"


def export(store, round_id, root):
    """Return None while incomplete. Completed leases are immutable, so concurrent exports agree."""
    summary = store.summary(round_id)
    if summary["active"] or summary["pending"] or summary["verified"] != summary["planned"]:
        return None
    rows = store.results(round_id)
    tasks = set(store.tasks(round_id))
    if (summary["round"] != round_id or not tasks or len(rows) != len(tasks) or len(rows) != summary["planned"]
            or {(r["alias"], r["case"]) for r in rows} != tasks):
        raise ValueError("round coverage does not match its manifest")
    policies = {r.get("submission_policy", "legacy-unspecified") for r in rows}
    if len(policies) != 1 or not all(isinstance(v, str) and v for v in policies):
        raise ValueError("inconsistent submission policy")
    summary.update(groups=list(_groups(rows, summary)), failed_attempts=len(store.failures(round_id)),
                   submission_policy=policies.pop())
    usage = [{k: row[k] for k in FIELDS if k in row and not isinstance(row[k], (list, dict))} for row in rows]
    out = Path(root) / f"round-{round_id}"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Publish the completion marker last. Separate temporary files allow simultaneous finishers.
    for name, data in (("usage.json", usage), ("summary.md", _report(summary)), ("summary.json", summary)):
        content = data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        with NamedTemporaryFile(dir=out, mode="w", encoding="utf-8", delete=False) as stream:
            stream.write(content)
        Path(stream.name).replace(out / name)
    return summary
