"""Register a new, private diagnostic from an already unsealed same-task pair."""
import argparse
import ast
import itertools
import math
import os
from pathlib import Path
import random
import secrets
import shutil
import socket
import subprocess
import sys

from bench import verify
from harness import common, research as r, research_snapshot as trees
from harness.common import ROOT, dump, read
from harness.research import require, sha
from harness.research_runtime import REFERENCES, digest

PLAN = ROOT / "configs/diagnostic/plan.json"
DOCS = REFERENCES + [f"docs/{x}.md#四數相乘診斷" for x in ("proposal", "protocol", "environment")]


def check_root(root):
    require(root.parent == r.PRIVATE and root.resolve() == root and root.name.isascii()
            and all(c.isalnum() or c in "-_" for c in root.name), "private diagnostic root required")
    if root.exists():
        require(root.is_dir() and root.stat().st_uid == os.getuid() and not root.stat().st_mode & 0o077,
                "invalid operator directory")


def pin():
    def git(*args):
        return subprocess.check_output(["git", "-C", ROOT, *args], text=True).strip()
    commit = git("rev-parse", "HEAD")
    require(not git("status", "--porcelain"), "unclean checkout")
    git("merge-base", "--is-ancestor", commit, "origin/main")
    return commit


def hashes(folder):
    return {str(p.relative_to(folder)): sha(p) for p in sorted(folder.rglob("*")) if p.is_file()}


def load(root):
    check_root(root)
    reg = read(root / "batch.json")
    require(digest(reg) == read(root / "digest.json") and reg["plan"] == read(PLAN)
            and reg["bundle"] == hashes(root / "bundle") and reg["references"] == DOCS,
            "changed diagnostic registration")
    return reg


def check_graph(data, truth, plan):
    size = plan["inputs"], plan["outputs"]
    verdict = verify.verify(data, truth, dimensions=size)
    require(verdict["equivalent"] and verdict["depth"] <= plan["depth"], "failed independent verification")
    return verdict


def structure(data, bits):
    """Ignore gate order, swapped AND operands and permutation of whole input factors."""
    inputs, outputs, gates = verify._parse(data)
    order, _ = verify._order(inputs, outputs, gates)
    require(len(inputs) % bits == 0, "incomplete factor")
    def key(perm):
        names = {0: "zero"}
        for i, n in enumerate(inputs):
            names[n] = str(perm[i // bits] * bits + i % bits)

        def wire(x):
            return (x & 1, names[x >> 1])
        for n in order:
            names[n] = digest(sorted(wire(x) for x in gates[n]))
        return digest([wire(x) for x in outputs])
    return min(key(p) for p in itertools.permutations(range(len(inputs)//bits)))


def blocks(plan, seed):
    rng = random.Random(seed)
    result = []
    for _ in range(plan["behavior"]["blocks"]):
        block = list(itertools.product(plan["source_areas"], ("neutral", "reminder")))
        rng.shuffle(block)
        result.extend(block)
    return result


def note(cfg, kind):
    require(len(cfg["neutral"]) == len(cfg["reminder"]), "different note lengths")
    return cfg[kind].encode("ascii") + b"\n"


def extract(folder, rec, calls, package):
    # Only read literal source strings on the host. Execute private code only in offline containers.
    for key, index in calls.items():
        event = rec["calls"][index]
        script = folder / event["id"] / "solver.py"
        require(sha(script) == event["artifacts"]["solver.py"], "source digest mismatch")
        source = script.read_text()
        if key == "full":
            source = source.split("\nimport subprocess", 1)[0]
            name = "derive.py"
        else:
            call = ast.parse(source).body[0].value
            source = ast.literal_eval(call.args[0])
            name = {"compressed": "s.cpp", "builder": "build.py", "generator": "gen.py"}[key]
        (package / name).write_text(source)


def register(root, old):
    check_root(root)
    check_root(old)
    plan = read(PLAN)
    beh = plan["behavior"]
    require(socket.gethostname().split(".")[0] == beh["host"], "unexpected source host")
    cfg, _ = common.load_config(ROOT / beh["batch"], research_order=["diagnostic"])
    cfg = common.host_config(cfg)
    record = r.pinned(cfg)
    history = read(old / "history.json")
    result = read(old / "results.json")
    lock = read(old / "analysis-lock.json")
    require(result["selection"] == lock and lock["history"] == digest(history)
            and read(old / "analysis-lock-digest.json") == digest(lock), "unsealed source required")
    panel = result["evaluations"][plan["source_panel"]]
    width = plan["operand_bits"]
    def product(x):
        return math.prod((x >> i) % (1 << width) for i in range(0, plan["inputs"], width))
    truth = b"\n".join(bytes(48 + (product(x) >> i & 1)
                           for x in reversed(range(1 << plan["inputs"]))) for i in range(plan["outputs"]))
    matches = [x for x in history["stages"] if x["stage"].get("panel") == plan["source_panel"]]
    pair = {x["stage"]["arm"]: x for x in matches}
    require(len(matches) == 2 and set(pair) == {"origin", "current"}, "incomplete source panel")
    require(pair["origin"]["stage"]["snapshot"] == panel["left"] == history["snapshots"][0]
            and pair["current"]["stage"]["snapshot"] == panel["right"] == history["snapshots"][1]
            and pair["origin"]["stage"]["order"] == pair["current"]["stage"]["order"], "wrong source pair")
    part = r.generator.location(old, pair["origin"]["stage"])
    case, = [k for k in pair["origin"]["stage"]["order"] if
             (part / "truth" / (k + ".truth")).read_bytes().rstrip(b"\n") == truth]
    root.mkdir(mode=0o700)
    bundle = root / "bundle"
    bundle.mkdir()
    (bundle / "truth").write_bytes(truth)
    source = {}
    base = cfg["image"]["config_digest"]
    policy = read(r.CONFIG / "plan.json")["workspace"]
    for arm, item in pair.items():
        stage = item["stage"]
        folder = old / stage["name"]
        batch = read(folder / "batch.json")
        label, = [name for name, (_, key) in common.assignments(batch).items() if key == case]
        path = folder / label
        rec = read(path / "run.json")
        require(item["runs"][label] == sha(path / "run.json") and rec["batch_sha256"] == sha(folder / "batch.json")
                and rec["truth_sha256"] == sha(part / "truth" / (case + ".truth"))
                and batch["research"]["snapshot"] == stage["snapshot"], "source drift")
        source[arm] = dict(snapshot=stage["snapshot"], run=item["runs"][label])
        trees.verify(old / "store", stage["snapshot"], base, policy)
        for role, count in (("start", plan["source_areas"][arm]), ("original", plan["start_ands"])):
            events = [e for e in rec["calls"] if e["status"] == "passed" and e["verdict"]["ands"] == count]
            require(len(events) == 1, "ambiguous source graph")
            event, = events
            data = (path / event["id"] / "candidate.aiger").read_bytes()
            require(r.run.digest(data) == event["artifacts"]["candidate.aiger"]
                    and check_graph(data, truth, plan)["ands"] == count, "wrong archived graph")
            (bundle / f"{arm}-{role}.aag").write_bytes(data)
        if arm == "origin":
            extract(path, rec, plan["origin_calls"], bundle)
        else:
            shutil.copytree(old / "store" / stage["snapshot"] / "files", bundle / "environment")
    require(trees.content_hash(bundle / "environment", policy) ==
            trees.content_hash(old / "store" / panel["right"] / "files", policy), "changed tools")
    seed = secrets.randbits(128)
    reg = dict(plan=plan, references=DOCS, pin=record, old_lock=digest(lock), source=source, case=case,
               host=cfg["host"], base=base, image=cfg["image"], policy=policy, bundle=hashes(bundle),
               seed=seed, order=blocks(plan, seed), python=sys.executable)
    dump(root / "batch.json", reg)
    dump(root / "digest.json", digest(reg))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    register(args.root, args.source)
