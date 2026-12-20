"""Compare effort settings in two independently audited development batches.

Run python3 -m harness.compare A B --out NEW_DIR. Both inputs need usage.json
and per-run records with the actual host and mode. Shared compute also requires
batch.json. Unmatched rows remain visible.
"""

import argparse
import csv
from pathlib import Path

from harness.audit import csv_value
from harness.common import dump, read


def scheduling_mode(batch):
    """Records predating shared compute used dedicated slots."""
    if not isinstance(batch, dict):
        raise ValueError("invalid batch record")
    if "scheduling" not in batch:
        return "dedicated"
    policy = batch["scheduling"]
    if not isinstance(policy, dict) or policy.get("mode") != "shared_compute":
        raise ValueError("invalid scheduling mode")
    return policy["mode"]


def index(root):
    try:
        batch = read(root / "batch.json")
    except FileNotFoundError:
        batch = {}  # Legacy effort comparisons require only usage and run records.
    scheduling = scheduling_mode(batch)
    rows = {}
    for row in read(root / "usage.json"):
        key = row["case"], row["model"]
        if key in rows:
            raise ValueError(f"ambiguous case/model in {root.name}: {key}")
        row["scheduling_mode"] = scheduling
        rows[key] = row
        if row["state"] != "verified":
            continue
        label = row["label"]
        if not label or Path(label).name != label or label == "..":
            raise ValueError("invalid run label")
        run = read(root / label / "run.json")
        if run.get("scheduling_mode", "dedicated") != scheduling:
            raise ValueError(f"{label}: scheduling mode differs from batch")
        if (run["case_name"], run["model"], run["requested_effort"]) != (*key, row["effort"]):
            raise ValueError(f"usage and run disagree: {label}")
        row.update(host=run.get("host"), mode=run.get("mode"), profile=run["resources"]["sha256"],
                   image=run["versions"]["image_id"], truth=run["truth_sha256"],
                   timeout=run["timeout"], children=run["max_parallel_children"],
                   provider_retry=run.get("provider_retry"))
    return rows


def compare(case, model, a, b):
    pair = dict(case=case, model=model, state="missing_or_unusable")
    metrics = ("ands", "depth", "seconds", "first_seconds", "total", "output")
    for prefix, row in (("a", a), ("b", b)):
        for field in ("effort", "host", "mode", "scheduling_mode", "state", "stop", "passed", "token_status", *metrics):
            pair[f"{prefix}_{field}"] = row.get(field)
    if any(row.get("state") != "verified" or not row.get("effort") for row in (a, b)):
        return pair
    if a["effort"] == b["effort"]:
        pair["state"] = "same_effort"
        return pair
    required = ("host", "mode", "scheduling_mode", "profile", "image", "prompt_sha256", "truth", "timeout", "served",
                "provider_retry")
    if (any(not a.get(k) or a[k] != b.get(k) for k in required) or a["children"] != b["children"]
            or a["mode"] not in ("cpu", "gpu")):
        pair["state"] = "environment_mismatch"
        return pair
    pair["state"] = "paired"
    both = a["passed"] and b["passed"]
    pair["coverage"] = "both" if both else "a_only" if a["passed"] else "b_only" if b["passed"] else "neither"
    for name in metrics:
        if name in ("total", "output") and any(row.get("token_status") != "complete" for row in (a, b)):
            continue
        if name in ("ands", "depth", "first_seconds") and not both:
            continue
        if a.get(name) is not None and b.get(name) is not None:
            pair[f"b_minus_a_{name}"] = round(b[name] - a[name], 3)
    return pair


def export(left, right, out):
    a, b = index(left), index(right)
    keys = sorted(a.keys() | b.keys())
    if not keys:
        raise ValueError("no rows to compare")
    pairs = [compare(*key, a.get(key, {}), b.get(key, {})) for key in keys]
    out.mkdir(mode=0o700)
    dump(out / "pairs.json", pairs)
    with (out / "pairs.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in pairs for k in row)))
        writer.writeheader()
        writer.writerows({k: csv_value(v) for k, v in row.items()} for row in pairs)
    return int(any(pair["state"] != "paired" for pair in pairs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if Path("/var/tmp/aig-lab").resolve() not in args.out.resolve().parents:
        parser.error("use a new private directory under /var/tmp/aig-lab/")
    return export(args.left, args.right, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
