"""Host-only, post-freeze sampling. No generator state is mounted in model containers."""

import csv
import json
from pathlib import Path
import random
import secrets
import tempfile
import time

from bench import run
from bench.verify import verify
from harness import research_data as data, slots
from harness.common import ROOT, dump, read
from harness.research_functions import describe
from harness.research_runtime import CONFIG, digest


def settings():
    g = read(CONFIG / "generator.json")
    families = g["families"]
    if (not families or len(set(families)) != len(families)
            or not set(g["development_only"]) <= set(families)
            or not g["widths"] or any(type(w) is not int or w < 4 or 2*w > 16 for w in g["widths"])
            or type(g["reserve_families"]) is not int or g["reserve_families"] < 0
            or type(g["reference_timeout_seconds"]) is not int or g["reference_timeout_seconds"] <= 0):
        raise ValueError("invalid generator configuration")
    return g


def token(kind, value):
    return run.digest(f"{kind}:{value.casefold()}".encode())


def registry(path):
    entries = read(data._file(path)) if path.exists() else {}
    held, dev = set(), set()
    for record in entries.values():
        held.update(record["heldout"])
        dev.update(record["development"])
    return held, dev


def layout(plan, exposure, ledger):
    g = settings()
    data.validate_exposure(exposure)
    held, dev = registry(ledger)
    excluded = {s.casefold() for s in exposure["families"]} | set(g["development_only"])
    available = [f for f in g["families"] if token("family", f) not in held]
    eligible = [f for f in available if f not in excluded and token("family", f) not in dev]
    seed = secrets.token_hex()
    rng = random.Random(seed)
    rng.shuffle(eligible)
    if len(eligible) < plan["heldout_cases"]:
        raise ValueError("not enough unseen families")
    pool = eligible[:plan["heldout_cases"] + g["reserve_families"]]
    training = [f for f in available if f not in pool]
    stream = plan["stream"]
    if len(training) < stream["development_per_round"]:
        raise ValueError("not enough distinct development families per round")

    def keys(count):
        return ["q" + secrets.token_hex(12) for _ in range(count)]

    panels = dict(rounds=[dict(development=keys(stream["development_per_round"]),
                               evaluation=keys(stream["evaluation_per_round"]))
                         for _ in range(plan["iterations"])], final=keys(stream["final_cases"]))
    return panels, dict(seed=seed, historical_truths=sorted(historical_truths(exposure)), development=training, heldout=pool, exposure=exposure,
                        settings=g, profile=digest(read(ROOT / g["reference_resources"])))


def make_task(family, width, depth):
    n, m, source, meaning, rtl = describe(family, width)
    return {"case.json": json.dumps(dict(inputs=n, outputs=m, depth=depth)),
            "function.py": source, "task.txt": meaning}, rtl


# Only the public specification and the independently authored RTL enter the reference sandbox.
_REFERENCE = """
from pathlib import Path
import json, subprocess, sys
from function import f
case = json.loads(Path('/task/case.json').read_bytes())
n, m = case['inputs'], case['outputs']
values = [f(i) for i in range(1 << n)]
if any(type(v) is not int or not 0 <= v < 1 << m for v in values):
    raise ValueError("invalid function output")
if not all(any(v != values[i ^ (1 << j)] for i,v in enumerate(values)) for j in range(n)):
    raise ValueError("unused input")
truth = b'\\n'.join(bytes(48 + ((v >> j) & 1) for v in reversed(values)) for j in range(m))
Path('ref.v').write_text(rtl)
subprocess.run(['yosys', '-q', '-p', flow], stdout=subprocess.DEVNULL, check=True)
sys.stdout.buffer.write(truth + Path('ref.aig').read_bytes())
"""


def check_reference(raw, spec):
    n, m = run.dimensions(spec)
    size = m * (1 << n) + m - 1
    truth, graph = raw[:size], raw[size:]
    result = verify(graph, truth, dimensions=(n, m))
    if not result["equivalent"]:
        raise ValueError(f"reference disagrees at input {result['counterexample']}")
    if not result["ands"]:
        raise ValueError("constant or wiring-only problem")
    return truth, graph, result


def synthesize(folder, public, rtl, g, docker, limits, image):
    task = folder / "task"
    task.mkdir(parents=True)
    for name, text in public.items():
        (task / name).write_text(text)
    (folder / "solver.py").write_text(f"rtl={rtl!r}\nflow={g['synthesis']!r}\n" + _REFERENCE)
    start = time.monotonic()
    if run.run_solver(docker, limits, folder, image, start + g["reference_timeout_seconds"]):
        raise RuntimeError("reference synthesis failed")
    truth, graph, result = check_reference((folder / "solver.stdout").read_bytes(), json.loads(public["case.json"]))
    return truth, graph, dict(result, seconds=time.monotonic()-start)


def historical_truths(exposure):
    known = set(exposure["truths"])
    for name, field in (("iwls-widths.csv", "sha256_lf_no_final_newline"), ("family-audit.csv", "truth_sha256")):
        with (ROOT / "data" / name).open() as f:
            known.update(row[field] for row in csv.DictReader(f))
    return known


def generate(folder, reg, stage, cfg, prior, ledger, seed):
    spec = reg["generator"]
    g = spec["settings"]
    profile = read(ROOT / g["reference_resources"])
    if digest(profile) != spec["profile"] or profile["gpus"]:
        raise ValueError("reference profile changed")
    split = stage["split"]
    held, dev = registry(ledger)
    blocked = held | dev
    known = set(spec["historical_truths"])
    rng = random.Random(seed)
    pool = [f for f in spec[split] if token("family", f) not in held]
    if split == "heldout":
        pool = [f for f in pool if token("family", f) not in dev]
    rng.shuffle(pool)
    counts = {}
    for row in prior["development"].values():
        counts[row["family"]] = counts.get(row["family"], 0) + 1
    pool.sort(key=lambda f: counts.get(f, 0))
    image = reg["actual"]["daemon_id"]
    cpuset, = cfg["cpusets"]
    audit = dict(versions={}, seed=seed, rejected=[], cases=[], split=split, fixed=reg["fixed"])
    docker, limits = run.local_docker(folder, audit, image, ROOT / g["reference_resources"], cpuset)
    (folder / "truth").mkdir()
    (folder / "inputs/cases").mkdir(parents=True)
    (folder / "graphs").mkdir()
    refs = {}
    with slots.reserve(profile, cpuset), (folder / "inputs/cases.jsonl").open("x") as output:
        families = iter(pool)
        for key in stage["order"]:
            for family in families:
                for width in rng.sample(g["widths"], len(g["widths"])):
                    public, rtl = make_task(family, width, cfg["depth"])
                    with tempfile.TemporaryDirectory(dir=folder) as temp:
                        truth, graph, metrics = synthesize(Path(temp), public, rtl, g, docker, limits, image)
                    sha = run.digest(truth)
                    if sha in known or token("truth", sha) in blocked or metrics["depth"] > cfg["depth"]:
                        audit["rejected"].append(dict(family=family, width=width, truth=sha,
                                                      reason="depth" if metrics["depth"] > cfg["depth"] else "duplicate"))
                        continue
                    break
                else:
                    continue
                break
            else:
                raise ValueError("exhausted distinct families for panel")
            known.add(sha)
            target = folder / "inputs/cases" / key
            target.mkdir()
            for name, text in public.items():
                (target / name).write_text(text)
            (folder / "truth" / (key + ".truth")).write_bytes(truth)
            (folder / "graphs" / (key + ".aig")).write_bytes(graph)
            record, _, _ = data._case(folder, key, cfg["depth"])
            print(json.dumps(record), file=output)
            refs[key] = {str(cfg["depth"]): metrics["ands"]}
            audit["cases"].append(dict(id=key, family=family, width=width, truth=sha, normalized=sha,
                                       reference=metrics["ands"], artifacts=record["artifacts"],
                                       graph=run.digest(graph), metrics=metrics))
    dump(folder / "references.json", dict(references=refs, rule=g["synthesis"], source=dict(fixed=reg["fixed"])))
    dump(folder / "draw.json", audit)


def location(root, stage):
    return root / "draws" / stage["order"][0]


def load_draw(folder, expected, stage, fixed):
    draw = read(folder / "draw.json")
    if (digest(draw) != expected or draw["fixed"] != fixed or draw["split"] != stage["split"]
            or [r["id"] for r in draw["cases"]] != stage["order"]):
        raise ValueError("changed problem draw")
    for row in draw["cases"]:
        graph = folder / "graphs" / (row["id"] + ".aig")
        if run.digest(graph.read_bytes()) != row["graph"]:
            raise ValueError("changed reference graph")
    return {r["id"]: r for r in draw["cases"]}


def restore(root, reg, history, sequence):
    """Reconstruct the private index only from draws committed before their first use."""
    index = dict(development={}, heldout={})
    if (reg["generator"]["settings"] != settings()
            or reg["generator"]["historical_truths"] != sorted(historical_truths(reg["generator"]["exposure"]))):
        raise ValueError("generator settings changed")
    committed = history.get("draws", {})
    known = set()
    for stage in sequence:
        key = stage["order"][0]
        if key in committed and key not in known:
            rows = load_draw(location(root, stage), committed[key], stage, reg["fixed"])
            index[stage["split"]].update(rows)
            known.add(key)
    if known != set(committed):
        raise ValueError("unexpected draw")
    for result in history["stages"]:
        if result["stage"]["order"][0] not in known:
            raise ValueError("lost draw")
    reg["index"] = index


def ensure(root, reg, history, stage, cfg):
    """Caller holds the study and global ledger locks. A failed preflight keeps its draw."""
    key = stage["order"][0]
    committed = history.setdefault("draws", {})
    if key in committed:
        return
    if stage["role"] != "inner":
        raise ValueError("missing development draw")
    folder = location(root, stage)
    folder.parent.mkdir(exist_ok=True)
    seed_file = folder.with_suffix(".seed")
    if not seed_file.exists():
        dump(seed_file, secrets.token_hex())
    ledger = root.parent / ".research-exposures.json"
    if not folder.exists():
        with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
            output = Path(temp) / key
            output.mkdir()
            generate(output, reg, stage, cfg, reg["index"], ledger, read(seed_file))
            output.rename(folder)
    draw = read(folder / "draw.json")
    if draw["seed"] != read(seed_file):
        raise ValueError("draw seed changed")
    expected = digest(draw)
    rows = load_draw(folder, expected, stage, reg["fixed"])
    evaluation = stage["split"] == "heldout"
    data.reserve(ledger, root.name + ":" + key, rows if evaluation else {}, {} if evaluation else rows,
                 fresh=True, generated=True)
    reg["index"][stage["split"]].update(rows)
    committed[key] = expected
    dump(root / "history.json", history)
