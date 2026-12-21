"""Compare two locked Astra snapshots after unsealing. Never pool E-series results."""

from collections import defaultdict
from math import exp, isfinite, log, sqrt
from statistics import mean, stdev

from harness.versions import reward


def _number(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _index(rows):
    groups = defaultdict(dict)
    cases = {}
    for row in rows:
        if (not all(isinstance(row[k], str) and row[k] for k in
                    ("snapshot", "base", "fixed", "case", "family", "truth", "task"))
                or row["split"] not in ("heldout", "development")
                or any(type(row[k]) is not int or row[k] < 0 for k in ("repeat", "depth", "reference"))):
            raise ValueError("missing research identity or reference")
        if any(row[k] != rows[0][k] for k in ("snapshot", "base", "fixed", "split")):
            raise ValueError("mixed research arm")
        identity = row["family"], row["truth"]
        if cases.setdefault(row["case"], identity) != identity:
            raise ValueError("inconsistent case family or truth")
        runs = groups[row["case"], row["depth"]]
        if row["repeat"] in runs:
            raise ValueError("duplicate research repeat")
        runs[row["repeat"]] = row
    return groups


def _arm(rows):
    areas, times, scores = [], [], []
    for r in rows:
        a = r["ands"]
        if (type(r["passed"]) is not bool or not _number(r["seconds"])
                or (a is not None and (type(a) is not int or a < 0))
                or r["passed"] != (a is not None)):
            raise ValueError("invalid audited measurement")
        if a is not None:
            areas.append(a)
        times.append(r["seconds"])
        scores.append(reward(r["reference"], a))
    return dict(n=len(rows), passed=len(areas), target_rate=len(areas) / len(rows),
                reward=mean(scores), seconds=mean(times), ands=mean(areas) if areas else None,
                seconds_sd=stdev(times) if len(times) > 1 else None,
                reward_sd=stdev(scores) if len(scores) > 1 else None,
                ands_sd=stdev(areas) if len(areas) > 1 else None)


def _point(left, right):
    a, b = _arm(left.values()), _arm(right.values())
    x, y = a["ands"], b["ands"]
    metrics = {f"{name}_{k}": side[k] for name, side in (("left", a), ("right", b))
               for k in ("target_rate", "reward", "seconds")}
    for k in ("target_rate", "reward", "seconds"):
        metrics[k + "_difference"] = b[k] - a[k]
    both = x is not None and y is not None
    metrics.update(ands_difference=y - x if both else None,
                   reduction=(x - y) / x if both and x else None,
                   log_ratio=log(y / x) if x and y else None)
    coverage = ("both" if both else "left_only" if x is not None else
                "right_only" if y is not None else "neither")
    return dict(left=a, right=b, coverage=coverage, **metrics)


def _stats(points):
    """Average within case, then family. Conditional area metrics omit unavailable points."""
    by_case = defaultdict(list)
    for p in points:
        by_case[p["family"], p["case"]].append(p)
    keys = ("left_target_rate", "right_target_rate", "target_rate_difference",
            "left_reward", "right_reward", "reward_difference",
            "left_seconds", "right_seconds", "seconds_difference",
            "ands_difference", "reduction", "log_ratio")
    families = {family: {} for family in sorted({f for f, _ in by_case})}
    result = dict(cases=len(by_case), coverage={k: sum(p["coverage"] == k for p in points)
                  for k in ("both", "left_only", "right_only", "neither")},
                  ratio_samples=sum(p["log_ratio"] is not None for p in points))
    result["family_se"] = {}
    for k in keys:
        per_family = defaultdict(list)
        for (family, _), rows in by_case.items():
            values = [p[k] for p in rows if p[k] is not None]
            if values:
                per_family[family].append(mean(values))
        for family in families:
            families[family][k] = mean(per_family[family]) if family in per_family else None
        values = [f[k] for f in families.values() if f[k] is not None]
        result[k] = mean(values) if values else None
        result["family_se"][k] = stdev(values) / sqrt(len(values)) if len(values) > 1 else None
    result["area_ratio_geomean"] = exp(result["log_ratio"]) if result["ratio_samples"] else None
    result["n_families"] = len(families)
    return result, families


def compare(left, right, excluded):
    """Caller enforces the preregistered schedule, including cells absent on both sides."""
    a, b = _index(left), _index(right)
    if left and right and left[0]["snapshot"] == right[0]["snapshot"]:
        raise ValueError("unchanged snapshot")
    points, unpaired = [], []
    result = dict(left=left[0]["snapshot"] if left else None, right=right[0]["snapshot"] if right else None,
                  split=(left or right)[0]["split"] if left or right else None, excluded=sorted(excluded),
                  points=points, unpaired=unpaired, overall=None, by_depth={}, families={})
    for case, depth in sorted(set(a) | set(b)):
        x, y = a[case, depth], b[case, depth]
        rows = [*x.values(), *y.values()]
        if all(r["family"] in excluded for r in rows):
            continue
        issues = [k for k in ("base", "fixed", "split", "truth", "task", "family", "reference")
                  if any(r[k] != rows[0][k] for r in rows)]
        if x.keys() != y.keys():
            issues.append("repeat")
        if any(r["state"] != "verified" for r in rows):
            issues.append("audit")
        if issues:
            unpaired.append(dict(case=case, depth=depth, reasons=issues,
                                 left_repeats=sorted(x), right_repeats=sorted(y)))
            continue
        points.append(dict(case=case, depth=depth, family=rows[0]["family"],
                           reference=rows[0]["reference"], **_point(x, y)))
    if points and not unpaired:
        result["overall"], result["families"] = _stats(points)
        for depth in sorted({p["depth"] for p in points}):
            result["by_depth"][str(depth)] = _stats([p for p in points if p["depth"] == depth])[0]
    return result


COSTS = ("budget_seconds", "seconds", "cpu_seconds", "gpu_seconds", "subscription_points",
         "total_tokens", "reasoning_tokens", "human_seconds")


def _total(rows):
    result = dict(n=len(rows), missing={})
    for k in COSTS:
        values = [r[k] for r in rows if r.get(k) is not None]
        if not all(map(_number, values)):
            raise ValueError(f"invalid cost: {k}")
        result["missing"][k] = len(rows) - len(values)
        result[k] = sum(values) if len(values) == len(rows) else None
    return result


def summarize_costs(costs):
    """Chronological stages include rejected and unchanged proposals. Unknown totals stay null."""
    groups = defaultdict(list)
    roles = {"inner": [], "outer": []}
    stages = []
    for cost in costs:
        role, snapshot = cost["role"], cost["snapshot"]
        if role not in roles or not isinstance(snapshot, str) or not snapshot:
            raise ValueError("invalid cost identity")
        groups[snapshot, role].append(cost)
        roles[role].append(cost)
        stages.append(dict(role=role, snapshot=snapshot, cost=_total([cost]),
                           cumulative_outer=_total(roles["outer"])))
    return dict(stages=stages, by_role={k: _total(v) for k, v in roles.items()},
                by_snapshot=[dict(snapshot=s, role=r, **_total(v)) for (s, r), v in groups.items()])
