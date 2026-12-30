"""Paired CPU engine study. Private outputs only. Never infer causation from tool use."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import re
import statistics

from bench.verify import verify
from harness.common import dump, read
from harness.front_score import pareto, score


def kind(args):
    if args[:1] == ["--help"]:
        return "help"
    if args[:1] != ["run"]:
        return "other"
    if args[1:2] == ["--help"] or args[1:] == ["search", "--settings"]:
        return "help"
    options = {"--seconds", "--wall", "--cpu-seconds", "--memory-mib", "--epochs", "--seed",
               "--out", "--threads", "--max-depth", "--epoch-ms", "--set"}
    i = 1
    while i < len(args) and args[i].startswith("-"):
        if args[i] not in options and args[i] not in {"--cpu", "--gpu", "--no-sandbox"}:
            return "other"
        i += 2 if args[i] in options else 1
    if i >= len(args):
        return "other"
    return "search" if args[i] == "search" else "cpp" if args[i].endswith(".cpp") else "string"


def failure(text):
    """Use only the error value, not metadata from the remainder of the summary."""
    text = text.strip()
    # entry.cpp stores up to 384 bytes starting at the error key, without
    # the opening brace. Decode just the value, including JSON escapes.
    field = re.match(r'"error"\s*:\s*', text)
    try:
        if field:
            text, _ = json.JSONDecoder().raw_decode(text[field.end():])
        elif text.startswith("{"):
            text = json.loads(text).get("error")
    except json.JSONDecodeError:
        return "incomplete summary"
    if not isinstance(text, str) or not text:
        return "no summary"
    if text.startswith("cannot read input or input too large:"):
        # Brackets alone also occur in literal indexed filenames.
        pattern = re.search(r"[*?]|\{[^{}]*(?:,|\.\.)[^{}]*\}", text)
        return "unexpanded pattern" if pattern else "read"
    if text.startswith("read "):
        return "format"
    if text.startswith("front candidate differs from the reference"):
        return "equivalence"
    for word in ("compile", "memory", "time limit", "signal", "differ", "epoch", "device",
                 "unknown", "invalid", "read", "keep", "flow failed"):
        if re.search(r"\b" + re.escape(word) + r"\b", text.lower()):
            return word
    return "other"


def usage(folder, row):
    attempt = folder / row["attempt"]
    path = attempt / "engine.calls"
    calls, errors, files = {}, Counter(), set()
    missing = not path.exists() or path.with_suffix(".missing").exists()
    # start pid:time hexargs...; end pid:time end code cpu [!hexerr] digests...
    for line in path.read_bytes().splitlines() if not missing else ():
        try:
            op, key, *items = line.decode("ascii").split(" ")
            if op == "start":
                args = [bytes.fromhex(a).decode(errors="replace") for a in items]
                calls[key] = dict(start=float(key.split(":")[1]), kind=kind(args))
            elif op == "end":
                end, code, cpu, *rest = items
                calls[key].update(end=float(end), code=int(code), cpu=float(cpu))
                if int(code):
                    error = bytes.fromhex(rest.pop(0)[1:]).decode(errors="replace") if rest and rest[0].startswith("!") else ""
                    errors[failure(error)] += 1
                files.update(rest)
            else:
                missing = True
        except (KeyError, ValueError, IndexError):
            missing = True
    modes = Counter(c["kind"] for c in calls.values())
    starts = [c["start"] for c in calls.values() if c["kind"] in ("string", "cpp", "search")]
    first = None
    if starts:
        when = min(starts)
        with (folder.parents[1] / (row["task"] + ".jsonl")).open() as events:
            # Freehand emits assistant only on tokenUsage/updated AFTER tool execution
            # (checked with a fake provider). Count prior completed responses, not tools.
            first = 1
            for line in events:
                event = json.loads(line)
                if event["observed_at"] > when:
                    break
                if event["type"] == "assistant":
                    first += 1
    cpu = sum(c.get("cpu", 0) for c in calls.values())
    return dict(modes=modes, errors=errors, missing=missing, first=first, engine_cpu=cpu,
                unfinished=sum("end" not in c for c in calls.values()),
                share=cpu / row["broker"]["cpu_seconds"] if row["broker"]["cpu_seconds"] else None,
                matches=sum(Path(g["file"]).stem in files for g in row["front"]), front=len(row["front"]))


def audit(folder, seed):
    row = read(folder / "run.json")
    if row["outcome"] != "complete" or row["seed"] != seed or row["audit"] or row["lost"]:
        raise ValueError("unsettled attempt")
    attempt = folder / row["attempt"]
    truth = (attempt / "truth").read_bytes()
    result = []
    for item in row["front"]:
        path = attempt / "circuits" / item["file"]
        data = path.read_bytes()
        checked = verify(data, truth)
        if path.stem != hashlib.sha256(data).hexdigest() or not checked["equivalent"] or any(
                checked[k] != item[k] for k in ("ands", "depth")):
            raise ValueError("front verification failed")
        result.append([item["depth"], item["ands"]])
    return result, usage(folder, row)


def paired(rows, cfg):
    if not rows:
        return None
    def difference(sample):
        baseline = sum(r[0] for r in sample)
        delta = sum(r[1] for r in sample) - baseline
        return delta / len(sample), 100 * delta / baseline if baseline else None
    rng = random.Random(cfg["bootstrap_seed"])
    n = cfg["resamples"]
    boot = [difference(rng.choices(rows, k=len(rows))) for _ in range(n)]
    def interval(samples):
        # An undefined resampled denominator precludes a relative interval.
        if None in samples:
            return None
        values = sorted(samples)
        return [values[int(n*.025)], values[n-1-int(n*.025)]]
    absolute, relative = difference(rows)
    return dict(cases=len(rows), delta=absolute, relative_percent=relative,
                ci95=interval([v[0] for v in boot]), relative_ci95=interval([v[1] for v in boot]))


def report(root, plan, seeds):
    cfg = plan["comparison"]
    refs = read(root / "references.json")
    methods = refs["runs"]
    old = {(c, s): host for c, s, host, *_ in read(root / "wall.json")}
    same, traces = {}, {}
    if seeds:
        methods["V4"] = {}
        pooled = root / "pool-hosts.json"
        hosts = read(pooled if pooled.exists() else root / "hosts.json")
        for name in refs["best"]:
            same[name] = []
            group = methods["V4"][name] = {}
            for seed in seeds:
                if (name, seed) not in old:
                    raise ValueError("missing historical host for a selected pair")
                candidates = [(h, root / prefix / name / f"freehand-{seed}") for h in hosts
                              for prefix in (h["prefix"], h.get("pool")) if prefix]
                matches = [(h, folder) for h, folder in candidates if (folder / "run.json").exists()]
                if len(matches) != 1:
                    raise ValueError("missing or duplicate completion")
                h, folder = matches[0]
                if old[name, seed] in h["same_type"]:
                    same[name].append(seed)
                group[str(seed)], traces[f"{name}-{seed}"] = audit(folder, seed)
                traces[f"{name}-{seed}"]["host"] = h["host"]
    if any(set(data) != set(refs["best"]) for data in methods.values()):
        raise ValueError("case sets differ from reference")
    used = seeds or plan["seeds"]
    scores = {m: {} for m in methods}
    for name, previous in refs["best"].items():
        points = previous + [p for front in methods.get("V4", {}).get(name, {}).values() for p in front]
        best = pareto(points, cfg["depth"])
        for method, runs in methods.items():
            scores[method][name] = {s: score(pareto(runs[name][str(s)], cfg["depth"]), best, cfg["cap"]) for s in used}
    means = {m: statistics.mean(statistics.mean(v.values()) for v in cases.values()) for m, cases in scores.items()}
    def pairs(subsets):
        rows = [[statistics.mean(scores[m][name][s] for s in subset) for m in ("V3", "V4")]
                for name, subset in subsets.items() if subset]
        return paired(rows, cfg)
    summary = dict(seeds=used, means=means)
    if traces:
        groups = list(traces.values())
        shares = [t["share"] for t in groups if t["share"] is not None and not t["missing"]]
        summary.update(paired=pairs({c: seeds for c in same}), same_cpu=pairs(same),
                       same_pairs=sum(map(len, same.values())), runs=len(groups),
                       users=sum(t["first"] is not None for t in groups),
                       by_mode=dict(Counter(m for t in groups for m in t["modes"])),
                       calls=dict(sum((t["modes"] for t in groups), Counter())),
                       failures=dict(sum((t["errors"] for t in groups), Counter())),
                       mean_share=statistics.mean(shares) if shares else None,
                       **{k: sum(t[k] for t in groups) for k in ("matches", "front", "missing", "unfinished")})
    return dict(summary=summary, traces=traces, scores=scores)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("stage", choices=("baseline", "interim", "final", "progress"))
    args = parser.parse_args()
    plan = read(Path("configs/agentq/v4.json"))
    if args.root.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("reports must stay outside the checkout")
    selected = {"baseline": [], "interim": plan["comparison"]["interim_seeds"], "final": plan["seeds"],
                "progress": [s for s in plan["seeds"] if (args.root / f"complete-{s}").exists()]}[args.stage]
    if args.stage != "baseline" and not selected:
        raise SystemExit("no complete seed")
    result = report(args.root, plan, selected)
    dump(args.root / f"{args.stage}.json", result)
    print(json.dumps(result["summary"], indent=2))
