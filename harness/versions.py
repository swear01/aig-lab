"""Compare an audited E0 batch with an audited E1 batch (docs/protocol.md, Reward 與正式比較).

    python3 -m harness.versions E0_BATCH E1_BATCH --e0-config configs/batches/A.json \
        --e1-config configs/batches/B.json --out /var/tmp/aig-lab/NEW_DIR

Both batches need batch.json, cases.jsonl, usage.json from harness.audit and per-run records.
A pair is one case and model. It is compared only when both runs are verified and agree on
effort, host, mode, resource profile, prompt, truth table, time limit, helpers and provider
retry policy, while each run's image is registered in its own arm's config and the two differ.
The task statement hash (goal, submit text, public files) replaces the prompt hash, because each
version owns its environment text. Each run must carry its config's version. A record from before
task_sha256 existed is accepted only if its prompt reproduces from the config's version files
(prompt_sha256 must match), and then task_sha256 is derived. Each arm's harness commit comes from
batch.json, else the oldest commit whose files match batch["source"], else "unknown".
For harness.compare's effort comparison on one image, see that module.
"""

import argparse
import csv
import json
import math
from pathlib import Path
import subprocess
from statistics import mean

from bench import run as bench_run
from harness.audit import csv_value
from harness.common import ROOT, dump, load_config, public_text, read, render_prompt, task_statement

TIE = 1e-9
SAME = ("effort", "host", "mode", "profile", "task_sha256", "truth", "timeout", "children",
        "provider_retry")
COST = "未計價，以 tokens 代替"


def source_commit(source, repo=ROOT):
    """Oldest main-line commit whose files equal the frozen sources, or None. Later commits that leave these
    files unchanged would match too, so the oldest is the one the batch can have run."""
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout

    # Cheap discriminator first, so most commits are skipped after one read.
    paths = sorted(source, key=lambda p: p != "harness/driver.py")
    for commit in git("rev-list", "--first-parent", "--reverse", "HEAD").decode().split():
        try:
            if all(bench_run.digest(git("show", f"{commit}:{path}")) == source[path] for path in paths):
                return commit
        except subprocess.CalledProcessError:
            continue
    return None


def harness_commit(batch):
    return batch.get("harness_commit") or source_commit(batch["source"])


def task_hash(cfg, root, label, record, row):
    """The run's task statement hash; legacy records must reproduce their prompt from the version."""
    if "task_sha256" in record:
        if record.get("version") != cfg["version"]:
            raise ValueError(f"{label} ran another research version than its config")
        return record["task_sha256"]
    public = public_text(root / label / "task")
    prompt = render_prompt(cfg["environment"], cfg["task_text"], record["timeout"],
                           record["max_parallel_children"], public)
    if bench_run.digest(prompt.encode()) != row["prompt_sha256"]:
        raise ValueError(f"{label}: legacy record does not reproduce from configs/versions/{cfg['version']}")
    return bench_run.digest(task_statement(cfg["task_text"], record["timeout"], public).encode())


def arm(root, config):
    """Load one batch and check that it ran the given config with an image registered there."""
    batch = read(root / "batch.json")
    cfg, _ = load_config(config)
    name = str(config.resolve().relative_to(ROOT))
    image = batch["identity"]["daemon_id"]
    if batch["config"] != name or image not in cfg["image"]["daemon_ids"]:
        raise ValueError(f"{root.name} did not run {name} with an image registered there")
    cases = {c["id"]: c for c in map(json.loads, (root / "cases.jsonl").read_text().splitlines())}
    if list(cases) != batch["order"]:
        raise ValueError(f"case list of {root.name} differs from its batch")
    rows = {}
    for row in read(root / "usage.json"):
        key = row["case"], row["model"]
        if key in rows or row["case"] not in cases:
            raise ValueError(f"duplicate or unknown case/model in {root.name}: {key}")
        rows[key] = row
        if row["state"] != "verified":
            continue
        label = row["label"]
        if not label or Path(label).name != label or label == "..":
            raise ValueError("invalid run label")
        run = read(root / label / "run.json")
        if (run["case_name"], run["model"], run["requested_effort"]) != (*key, row["effort"]):
            raise ValueError(f"usage and run disagree: {label}")
        if run["versions"]["image_id"] != image:
            raise ValueError(f"{label} ran another image than its batch")
        timing = row.get("timing") if isinstance(row.get("timing"), dict) else {}
        inference = row.get("inference") if isinstance(row.get("inference"), dict) else {}
        row.update(host=run.get("host"), mode=run.get("mode"), profile=run["resources"]["sha256"],
                   task_sha256=task_hash(cfg, root, label, run, row), truth=run["truth_sha256"],
                   timeout=run["timeout"], children=run["max_parallel_children"],
                   provider_retry=run.get("provider_retry"), model_wait=timing.get("model_wait_seconds"),
                   # Lower bounds or unknowns must not make an arm look cheaper.
                   complete=dict(seconds="complete", total=row.get("token_status"),
                                 reasoning=inference.get("reasoning_status"),
                                 model_wait=timing.get("model_wait_status")),
                   solutions=[(c["verdict"]["depth"], c["verdict"]["ands"])
                              for c in run["calls"] if c["status"] == "passed"])
    return dict(batch=batch, image=image, cases=cases, rows=rows, commit=harness_commit(batch))


def same_cases(e0, e1):
    """Cross-version comparisons use the same case list, splits and references."""
    if list(e0["cases"]) != list(e1["cases"]):
        raise ValueError("the two batches ran different case lists")
    for case, a in e0["cases"].items():
        b = e1["cases"][case]
        for field in ("family", "split", "truth_sha256", "case", "references"):
            if a.get(field) != b.get(field):
                raise ValueError(f"{case}: {field} differs between the batches")
    if e0["image"] == e1["image"]:
        raise ValueError("E0 and E1 ran the same image")


def area(solutions, limit):
    """Smallest verified AND count within the depth limit; a shallower graph also counts."""
    return min((ands for depth, ands in solutions if depth <= limit), default=None)


def reward(reference, ands):
    if reference is None:
        return None
    return 0.0 if ands is None else (reference + 1) / (reference + ands + 2)


def compare(case, model, record, a, b, depth):
    pair = dict(case=case, model=model, family=record.get("family"), state="missing_or_unusable")
    for prefix, row in (("e0", a), ("e1", b)):
        for field in ("label", "effort", "state", "stop", "passed", "token_status", "seconds",
                      "total", "reasoning", "model_wait", "error"):
            pair[f"{prefix}_{field}"] = row.get(field)
        for field, status in row.get("complete", {}).items():
            pair[f"{prefix}_{field}_status"] = status
    if any(row.get("state") != "verified" for row in (a, b)):
        return pair
    if any(a.get(k) is None or a[k] != b.get(k) for k in SAME) or a["mode"] not in ("cpu", "gpu"):
        pair["state"] = "environment_mismatch"
        pair["mismatch"] = [k for k in SAME if a.get(k) is None or a[k] != b.get(k)]
        return pair
    pair["state"] = "paired"
    references = record.get("references") or {str(depth): None}
    points = []
    for limit, ref in sorted(references.items(), key=lambda item: int(item[0])):
        a0, a1 = area(a["solutions"], int(limit)), area(b["solutions"], int(limit))
        point = dict(depth=int(limit), reference=ref, e0_ands=a0, e1_ands=a1,
                     e0_reward=reward(ref, a0), e1_reward=reward(ref, a1))
        if a0 is not None and a1 is not None:
            point["coverage"] = "both"
            if a0 > 0:
                point["reduction"] = (a0 - a1) / a0
            else:
                point["difference"] = a1 - a0
            if a0 > 0 and a1 > 0:
                point["ratio"] = a1 / a0
        else:
            point["coverage"] = "e0_only" if a0 is not None else "e1_only" if a1 is not None else "neither"
        points.append(point)
    pair["points"] = points
    if all(p["reference"] is not None for p in points):
        pair["e0_reward"] = mean(p["e0_reward"] for p in points)
        pair["e1_reward"] = mean(p["e1_reward"] for p in points)
        diff = pair["e1_reward"] - pair["e0_reward"]
        pair["outcome_rule"] = "reward"
    else:
        # Provisional until R exists: more depth targets met first, then fewer ANDs on common points.
        both = [p for p in points if p["coverage"] == "both"]
        met = sum(p["e1_ands"] is not None for p in points) - sum(p["e0_ands"] is not None for p in points)
        diff = met or sum(p["e0_ands"] - p["e1_ands"] for p in both)
        pair["outcome_rule"] = "provisional: targets met, then ANDs on common points"
    pair["outcome"] = "tie" if abs(diff) <= TIE else "e1_better" if diff > 0 else "e1_worse"
    return pair


def nested_mean(pairs, value):
    """Average depths within a case, cases within a family, then families. Unsolved points stay in."""
    families = {}
    for pair in pairs:
        values = [value(p) for p in pair["points"]]
        if any(v is None for v in values):
            return None
        families.setdefault(pair["family"], []).append(mean(values))
    return mean(mean(cases) for cases in families.values()) if families else None


def summarize(pairs):
    models = {}
    for model in dict.fromkeys(p["model"] for p in pairs):
        rows = [p for p in pairs if p["model"] == model]
        paired = [p for p in rows if p["state"] == "paired"]
        points = [pt for p in paired for pt in p["points"]]
        ratios = [pt["ratio"] for pt in points if "ratio" in pt]
        entry = dict(cases=len(rows), paired=len(paired),
                     unpaired={p["case"]: p["state"] for p in rows if p["state"] != "paired"})
        for name in ("e0", "e1"):
            entry[f"{name}_target_rate"] = nested_mean(paired, lambda pt: float(pt[f"{name}_ands"] is not None))
            entry[f"{name}_reward"] = nested_mean(paired, lambda pt: pt[f"{name}_reward"])
            for field in ("seconds", "total", "reasoning", "model_wait"):
                values = [p[f"{name}_{field}"] for p in paired]
                incomplete = sum(v is None or p[f"{name}_{field}_status"] != "complete"
                                 for v, p in zip(values, paired))
                # Any incomplete run makes the total unusable, as in harness.compare.
                entry[f"{name}_{field}_sum"] = None if incomplete else round(sum(values), 3)
                entry[f"{name}_{field}_incomplete"] = incomplete
        for field in ("target_rate", "reward"):
            e0, e1 = entry[f"e0_{field}"], entry[f"e1_{field}"]
            entry[f"{field}_difference"] = None if e0 is None or e1 is None else e1 - e0
        entry["area_ratio_geomean"] = math.exp(mean(map(math.log, ratios))) if ratios else None
        entry["area_ratio_samples"] = len(ratios)
        entry["points"] = {c: sum(pt["coverage"] == c for pt in points)
                           for c in ("both", "e0_only", "e1_only", "neither")}
        entry["cases_by_outcome"] = {o: [p["case"] for p in paired if p["outcome"] == o]
                                     for o in ("e1_better", "tie", "e1_worse")}
        entry["outcome_rules"] = sorted({p["outcome_rule"] for p in paired})
        models[model] = entry
    # Model differences are averaged with equal weight only over the same set of paired cases.
    sets = {frozenset(p["case"] for p in pairs if p["model"] == m and p["state"] == "paired") for m in models}
    overall = {}
    for field in ("target_rate", "reward"):
        diffs = [m[f"{field}_difference"] for m in models.values()]
        overall[f"{field}_difference"] = (mean(diffs) if len(sets) == 1 and models
                                          and all(d is not None for d in diffs) else None)
    overall["same_cases_for_all_models"] = len(sets) == 1
    return dict(models=models, overall=overall, cost=COST, tie_tolerance=TIE)


def report(summary, e0, e1):
    def show(value):
        return "—" if value is None else f"{value:.4f}" if isinstance(value, float) else str(value)

    def total(m, name, field):
        missing = m[f"{name}_{field}_incomplete"]
        return f"不可用（{missing} 組不完整）" if missing else show(m[f"{name}_{field}_sum"])

    lines = ["# E0 對 E1 比較", "",
             f"E0 {e0['batch']['id']}（{e0['batch']['config']}），E1 {e1['batch']['id']}（{e1['batch']['config']}）。"
             f"成本：{COST}。", "",
             f"harness commit：E0 {summary['e0_harness_commit'] or 'unknown'}，"
             f"E1 {summary['e1_harness_commit'] or 'unknown'}。", "",
             "| 模型 | 配對 | E0 達標率 | E1 達標率 | E0 reward | E1 reward | 面積比幾何平均（樣本） | "
             "E1 優／平／劣 | 只有 E0／只有 E1 達標點 | E0／E1 tokens | E0／E1 秒 |",
             "|---|---:|---:|---:|---:|---:|---|---|---|---|---|"]
    for model, m in summary["models"].items():
        outcome = "／".join(str(len(m["cases_by_outcome"][o])) for o in ("e1_better", "tie", "e1_worse"))
        lines.append(
            f"| {model} | {m['paired']}/{m['cases']} | {show(m['e0_target_rate'])} | {show(m['e1_target_rate'])} | "
            f"{show(m['e0_reward'])} | {show(m['e1_reward'])} | {show(m['area_ratio_geomean'])}（{m['area_ratio_samples']}） | "
            f"{outcome} | {m['points']['e0_only']}／{m['points']['e1_only']} | "
            f"{total(m, 'e0', 'total')}／{total(m, 'e1', 'total')} | "
            f"{total(m, 'e0', 'seconds')}／{total(m, 'e1', 'seconds')} |")
    for model, m in summary["models"].items():
        lines.append(f"- {model} 推理 tokens：E0 {total(m, 'e0', 'reasoning')}，E1 {total(m, 'e1', 'reasoning')}；"
                     f"模型等待秒數：E0 {total(m, 'e0', 'model_wait')}，E1 {total(m, 'e1', 'model_wait')}。")
    lines += ["", "各模型等權平均差值（E1−E0）：達標率 " + show(summary["overall"]["target_rate_difference"])
              + "，reward " + show(summary["overall"]["reward_difference"]) + "。"]
    for model, m in summary["models"].items():
        lines.append(f"- {model} 判定規則：{'、'.join(m['outcome_rules']) or '—'}；未配對："
                     + ("、".join(f"{c}（{s}）" for c, s in m["unpaired"].items()) or "無"))
    return "\n".join(lines) + "\n"


def export(e0_root, e1_root, e0_config, e1_config, out):
    e0, e1 = arm(e0_root, e0_config), arm(e1_root, e1_config)
    same_cases(e0, e1)
    depth = e0["batch"]["depth"]
    if e1["batch"]["depth"] != depth:
        raise ValueError("the two batches use different depth targets")
    keys = sorted(e0["rows"].keys() | e1["rows"].keys())
    if not keys:
        raise ValueError("no rows to compare")
    pairs = [compare(case, model, e0["cases"][case], e0["rows"].get((case, model), {}),
                     e1["rows"].get((case, model), {}), depth) for case, model in keys]
    summary = dict(summarize(pairs), e0_harness_commit=e0["commit"], e1_harness_commit=e1["commit"])
    out.mkdir(mode=0o700)
    dump(out / "pairs.json", pairs)
    dump(out / "summary.json", summary)
    (out / "summary.md").write_text(report(summary, e0, e1))
    flat = [{k: v for k, v in p.items() if k != "points"} for p in pairs]
    with (out / "pairs.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in flat for k in row)))
        writer.writeheader()
        writer.writerows({k: csv_value(v) for k, v in row.items()} for row in flat)
    return int(any(p["state"] != "paired" for p in pairs))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("e0", type=Path)
    parser.add_argument("e1", type=Path)
    parser.add_argument("--e0-config", required=True, type=Path)
    parser.add_argument("--e1-config", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if Path("/var/tmp/aig-lab").resolve() not in args.out.resolve().parents:
        parser.error("use a new private directory under /var/tmp/aig-lab/")
    return export(args.e0, args.e1, args.e0_config, args.e1_config, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
