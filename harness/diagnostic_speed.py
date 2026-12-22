"""Independent implementation-only intervention. Never stage a diagnostic graph."""
import argparse
import os
from pathlib import Path
import random
import shutil
import sys
import tempfile

from harness import billing, common, identity, preflight, research as r, research_probe, slots
from harness.diagnosis import DOCS, ROOT, digest, dump, load, read, require, sha, trees

SPEED = ROOT / "configs/diagnostic/speed.json"
HEADER = Path(__file__).with_name("diagnostic_clock.hpp")


def change(text, anchor, replacement):
    require(text.count(anchor) == 1, "unexpected source layout")
    return text.replace(anchor, replacement)


def instrument(text):
    text = change(text, "using Clock=chrono::steady_clock;", '#include "diagnostic_clock.hpp"')
    text = change(text, "Clock::time_point end;", "double end;")
    text = change(text, "Clock::now()>=end", "meter::cpu()>=end")
    text = change(text, "end=Clock::now()+chrono::milliseconds((int)(secs*1000));", "end=secs;")
    text = change(text, "s.N()>n+1&&!done()",
                  "s.N()>n+1&&(meter::fixed ? stepno<meter::fixed : !done())")
    text = change(text, "tried++;", "tried++;meter::candidate(root,x,base,s);")
    text = change(text, "best=s;age=0;", "best=s;age=0;meter::improvement(best,stepno);")
    text = change(text, "s=best;refresh();age=0;}", "s=best;refresh();age=0;} meter::state(stepno,r,slack,hit,age,s);")
    return change(text, "best.write(stdout);",
                  'fprintf(stderr,"candidates %llu\\n",meter::candidates);best.write(stdout);')


def fixture(rng, n, m, k):
    gates = []
    # Keep each gate reachable while mixing in earlier signals.
    for i in range(k):
        rhs = rng.randrange(1, n+i) * 2 + rng.randrange(2)
        gates.append(f"{2*(n+i+1)} {2*(n+i)+rng.randrange(2)} {rhs}")
    return "\n".join([f"aag {n+k} {n} 0 {m} {k}", *map(str, range(2,2*n+1,2)),
                      *[str(2*(n+k-i)) for i in range(m)], *gates])+"\n"


def profiles(speed):
    rng = random.Random(speed["profile_seed"])
    return {f"profile{i}.aag": fixture(rng, *args) for i, args in enumerate(speed["profile"])}


def prepare(root, folder, reg, cfg, pin, profile, speed):
    folder.mkdir()
    dev = folder / "development"
    dev.mkdir()
    for name, text in profiles(speed).items():
        (dev / name).write_text(text)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        source = Path(tmp) / "source"
        source.mkdir()
        core = root / "bundle/environment/pearl.cpp"
        (source/"pearl.cpp").write_text(instrument(core.read_text()))
        shutil.copy(HEADER, source / HEADER.name)
        snap = trees.freeze(source, folder/"store", reg["base"], reg["policy"])
    system = read(r.CONFIG / "plan.json")["system"]
    research = dict(snapshot=snap, fixed=digest(reg), store=str(folder/"store"), system=system,
                    base=reg["base"], policy=reg["policy"], split="profiling",
                    development_sha256=trees.content_hash(dev, reg["policy"]))
    env = r.environment("outer", cfg["duration"], cfg["children"])
    env["prompt"] = speed["prompt"].format(seconds=cfg["duration"], tool_info=env["tool_info"],
                                             compiler=" ".join(reg["plan"]["cpu"]["compiler"]))
    docker = ["docker","--config",str(folder/".docker"),"--host",r.run.docker_endpoint()]
    batch = dict(cfg, speed=speed, pin=pin, role="outer", research=research,
                 source=pin["source"], references=DOCS, identity=identity.verify_image(docker, reg["image"]),
                 cpu_model=next(x.split(":",1)[1].strip() for x in Path("/proc/cpuinfo").read_text().splitlines()
                                if x.startswith("model name")), host_python=sys.executable,
                 billing={"astra":billing.choose(cfg["models"]["astra"])}, header=sha(HEADER))
    batch["environment"] = env
    dump(folder / "batch.json", batch)
    checks = research_probe.check(folder, batch, profile)
    dump(folder / "checks.json", dict(probe=checks,batch=sha(folder/"batch.json")))


def command(root, action):
    reg = load(root)
    folder = root / "rewrite"
    speed = read(SPEED)
    b = reg["plan"]["behavior"]
    cfg, profile = common.load_config(ROOT / b["batch"], research_order=["profiling"])
    cfg = common.host_config(cfg)
    preflight.check_interpreter(cfg)
    require(cfg["host"] == b["host"] and not (slots._cores(speed["cpuset"]) & slots._cores(cfg["cpusets"][0]))
            and os.sched_getaffinity(0) == slots._cores(speed["cpuset"]), "incorrect rewrite slot")
    cfg.update(children=speed["children"], cpusets=[speed["cpuset"]], duration=speed["seconds"],
               subscription_stop_percent=b["subscription_stop_percent"])
    pin = r.pinned(cfg)
    if action == "prepare":
        return prepare(root, folder, reg, cfg, pin, profile, speed)
    batch = read(folder / "batch.json")
    require(batch["pin"] == pin and batch["speed"] == speed and batch["header"] == sha(HEADER)
            and batch["research"]["fixed"] == digest(reg) and batch["billing"]["astra"]["effective"] == "subscription"
            and read(folder / "checks.json")["batch"] == sha(folder / "batch.json")
            and batch["subscription_stop_percent"] == b["subscription_stop_percent"], "changed rewrite")
    research = batch["research"]
    trees.verify(folder / "store", research["snapshot"], reg["base"], reg["policy"])
    files = folder / "store" / research["snapshot"] / "files"
    require(sha(files / HEADER.name) == sha(HEADER)
            and (files / "pearl.cpp").read_text() == instrument((root / "bundle/environment/pearl.cpp").read_text())
            and research["development_sha256"] == trees.content_hash(folder / "development", reg["policy"])
            and {p.name:p.read_text() for p in (folder / "development").iterdir()} == profiles(speed),
            "changed rewrite inputs")
    out = folder / "run"
    if action == "audit":
        return archive(folder, batch, r.outer.audit(out, batch))
    require(not out.exists(), "spent rewrite")
    if not r.codex_quota.record(folder,batch):
        return os.EX_TEMPFAIL
    dump(folder / "progress.json", dict(halted=False))
    try:
        row = r.outer.execute(out, batch, folder/"development", folder/"candidate")
    finally:
        r.codex_quota.record(folder,batch)
    archive(folder, batch, row)


def archive(folder, batch, row):
    record = dict(evidence=sha(folder / "run/run.json"), row=row, cost=r.cost(folder, batch, [row]))
    path = folder / "audit.json"
    if path.exists():
        require(read(path) == record, "changed rewrite evidence")
    else:
        dump(path, record)
    candidate = folder / "candidate"
    require(row["candidate_sha256"] and
            row["candidate_sha256"] == trees.content_hash(candidate, batch["research"]["policy"])
            and {p.name for p in candidate.iterdir()} == {HEADER.name, "pearl.cpp"}
            and sha(candidate / HEADER.name) == sha(HEADER), "inadmissible rewrite delivery")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("action",choices=["prepare","run","audit"])
    args = parser.parse_args()
    os.umask(0o077)
    with slots.batch_lock(args.root,"rewrite"):
        raise SystemExit(command(args.root,args.action))
