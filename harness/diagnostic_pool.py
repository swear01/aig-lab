"""Freeze independent input graphs before measuring any solver."""
import argparse
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import time

from bench import resources, run
from harness import driver, identity, research_probe, slots
from harness.diagnosis import (DOCS, ROOT, check_graph, digest, dump, load, pin,
                               read, require, sha, structure, trees)
from harness.research_runtime import neutralize


def machine(root, reg):
    cpu = reg["plan"]["cpu"]
    host = socket.gethostname().split(".")[0]
    require(host == cpu["host"], "wrong CPU replay host")
    profile, raw = resources.load(ROOT / cpu["resources"])
    pairs = cpu["slots"]
    require(len(set(sum(pairs, []))) == len(pairs)*2, "CPU overlap")
    for a, b in pairs:
        for core in (a, b):
            require(slots._siblings(core) == {a, b}, "not an SMT pair")
            slots._check_l2(core, {a, b})
    docker = ["docker", "--config", str(root / ".docker"), "--host", run.docker_endpoint()]
    actual = identity.verify_image(docker, reg["image"])
    model = next(l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                 if l.startswith("model name"))
    return dict(commit=pin(), host=host, cpu_model=model, profile=profile, resources_sha256=run.digest(raw),
                identity=actual, references=DOCS, registration=digest(reg), config=cpu)


@contextmanager
def reserve(profile, pair):
    with ExitStack() as stack:
        for cpu in pair:
            stack.enter_context(slots.reserve(profile, str(cpu)))
        yield


@contextmanager
def sandbox(out, batch, pair):
    cpu = batch["config"]
    image = batch["identity"]["daemon_id"]
    cpuset = str(pair[0])
    record = dict(versions={}, host=batch["host"], cpu_model=batch["cpu_model"], cpuset=cpuset,
                  sibling=pair[1], commit=batch["commit"], registration=batch["registration"])
    docker, limits = run.local_docker(out, record, image, ROOT / cpu["resources"], cpuset)
    require(record["versions"]["image_id"] == image and record["resources"]["sha256"] ==
            batch["resources_sha256"], "changed image or profile")
    neutralize(out, limits)
    deadline = time.monotonic() + cpu["preflight_seconds"]
    with run.container(docker, image, deadline, driver.IDLE, limits) as name:
        run.checked([*docker, "start", name], run.remaining(deadline))
        info, = json.loads(run.checked([*docker, "inspect", name], run.remaining(deadline)).stdout)
        research_probe._isolation(info, out / "resources.txt")
        record["start"] = slots.measure(docker, name, deadline, batch["profile"], cpuset)
        yield docker, name, record
        deadline = time.monotonic() + cpu["preflight_seconds"]
        record["end"] = slots.measure(docker, name, deadline, batch["profile"], cpuset)
        require(not any(slots.memory_events(record["start"], record["end"]).values()), "memory event")


def send(docker, name, reg, root, files):
    bundle = root / "bundle"
    policy = reg["policy"]
    payload = {"environment": trees._tree(bundle / "environment", policy),
               "material": [row for row in trees._tree(bundle, policy) if row[0] in files]}
    require(len(payload["material"]) == len(files), "missing input")
    trees._exec(docker, name, time.monotonic()+reg["plan"]["cpu"]["preflight_seconds"],
                policy, "stage", payload)


_GENERATE = """
import json, os, subprocess, sys
from pathlib import Path
from environment import polish, ascii_aig
from aigtools import Aig
plan=json.loads(sys.argv[1])
arm=sys.argv[2]
cfg=plan['generation']
if arm=='origin':
    os.chdir('material')
    subprocess.run(['python3','gen.py'],check=True)
    subprocess.run([*plan['cpu']['compiler'],'s.cpp','-o','generate'],check=True)
    raw=Path('start').read_bytes()
    assert subprocess.check_output(['python3','build.py','start'])==Path('origin-start.aag').read_bytes()
else:
    g=Aig.read('material/current-start.aag')
for line in sys.stdin:
    seed=int(line)
    if arm=='origin':
        Path('out').unlink(missing_ok=True)
        subprocess.run(['./generate',str(seed),'out'],input=raw,stderr=subprocess.PIPE,check=True)
        graph=subprocess.check_output(['python3','build.py','out']).decode() if Path('out').exists() else None
    else:
        graph=ascii_aig(polish(g,seconds=cfg['polish_seconds'],limit=plan['depth'],
                               jobs=cfg['jobs'],seed=seed))
    print(json.dumps(graph),flush=True)
"""


def produce(root, arm, pair, batch, reg, accept):
    plan = reg["plan"]
    out = root / "pool" / arm
    out.mkdir()
    files = ["current-start.aag"] if arm == "current" else ["s.cpp", "gen.py", "build.py", "origin-start.aag"]
    with reserve(batch["profile"], pair), sandbox(out, batch, pair) as (docker, name, record):
        send(docker, name, reg, root, files)
        cmd = [*docker, "exec", "-i", name, "python3", "-B", "-c", _GENERATE, json.dumps(plan), arm]
        with (out / "errors.log").open("wb") as log, subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log) as proc:
            try:
                for index in range(plan["generation"]["attempts"]):
                    seed = plan["generation"]["seed"] + index
                    proc.stdin.write(f"{seed}\n".encode())
                    proc.stdin.flush()
                    require(select.select([proc.stdout], [], [], batch["config"]["preflight_seconds"])[0],
                            "generator timeout")
                    line = proc.stdout.readline()
                    require(line, "generator stopped, see private errors.log")
                    raw = json.loads(line)
                    if accept(arm, seed, raw.encode() if raw else None):
                        break
            finally:
                proc.stdin.close()
            require(proc.wait(timeout=batch["config"]["preflight_seconds"]) == 0, "generator failure")
    dump(out / "run.json", record)


def build(root):
    reg = load(root)
    plan = reg["plan"]
    batch = machine(root, reg)
    require(batch["commit"] == reg["pin"]["revision"], "wrong generator commit")
    pool = root / "pool"
    pool.mkdir()
    dump(pool / "batch.json", batch)
    unique = set()
    truth = (root / "bundle/truth").read_bytes()
    chosen = {k: [] for k in plan["source_areas"]}

    def accept(arm, seed, data):
        row = dict(arm=arm, seed=seed, selected=False)
        if data:
            verdict = check_graph(data, truth, plan)
            row.update(ands=verdict["ands"], depth=verdict["depth"], sha256=run.digest(data))
            if verdict["ands"] == plan["start_ands"]:
                key = structure(data, plan["operand_bits"])
                row["structure"] = key
                if key not in unique:
                    unique.add(key)
                    row.update(selected=True, file=f"{arm}-{len(chosen[arm])}.aag")
                    (pool / row["file"]).write_bytes(data)
                    chosen[arm].append(row)
        with (pool / "attempts.jsonl").open("a") as log:
            print(json.dumps(row), file=log)
        return len(chosen[arm]) == plan["graphs_per_source"]

    for arm in chosen:
        accept(arm, None, (root / "bundle" / (arm+"-original.aag")).read_bytes())
        require(len(chosen[arm]) == 1, "originals must be distinct")
    for i, arm in enumerate(chosen):
        produce(root, arm, batch["config"]["slots"][i], batch, reg, accept)
    require(all(len(xs) == plan["graphs_per_source"] for xs in chosen.values()), "insufficient distinct graphs")
    dump(pool / "frozen.json", dict(graphs=chosen, attempts=sha(pool / "attempts.jsonl"),
                                    batch=sha(pool / "batch.json")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    os.umask(0o077)
    build(parser.parse_args().root)
