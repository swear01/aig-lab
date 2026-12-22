"""Runs inside the disposable solver namespace only. No references or previous scores."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time


def cpu():
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


def change(text, before, after):
    if text.count(before) != 1:
        raise ValueError("source layout changed")
    return text.replace(before, after)


def build(solver, command):
    if solver == "full_function":
        subprocess.run(["python3", "-B", "derive.py"], check=True)
        code = Path("f.cpp").read_text()
        code = change(code, "i<600000", "clock()/(double)CLOCKS_PER_SEC<atof(argv[3])")
        code = change(code, "ofstream f(argv[2]);",
                      'ofstream f(string(argv[2])+to_string(i)+".custom");'
                      'f<<setprecision(16)<<clock()/(double)CLOCKS_PER_SEC<<endl;')
        Path("solver.cpp").write_text(code)
    subprocess.run([*command, "solver.cpp", "-o", "solver"], check=True)


def optimize(data, spec, runtime):
    from aigtools import Aig
    file = Path("environment/polish.py")
    text = file.read_text()
    text = change(text, "end = time.monotonic() + seconds", "end = seconds")
    text = change(text, "end - time.monotonic()", "end - elapsed()")
    text = change(text, "p = subprocess.run(args,", "before_core()\n                p = subprocess.run(args,")
    text = change(text, "g = Aig.parse(p.stdout)", "after_core(p.stderr)\n                g = Aig.parse(p.stdout)")
    text = change(text, "best = g\n", "best = g\n                observe(g)\n")
    file.write_text(text)
    mod = importlib.import_module("environment.polish")
    mod._compiler = lambda: (None, "./solver")
    starts, counts, accepted = [], [], []

    def before():
        os.environ["AIG_TIMELINE"] = "hit"+str(len(starts))
        starts.append(elapsed())

    def after(stderr):
        line, = [x for x in stderr.splitlines() if x.startswith(b"candidates ")]
        counts.append(int(line.split()[1]))

    def observe(g):
        accepted.append((elapsed(), mod.ascii_aig(g)))

    def elapsed():
        return cpu() - zero

    mod.before_core, mod.after_core, mod.observe, mod.elapsed = before, after, observe, elapsed
    graph = Aig.parse(data)
    zero = cpu()
    mod.polish(graph, seconds=runtime, jobs=spec["jobs"], seed=spec["seed"],
               limit=spec["depth"], use_abc=spec["use_abc"])
    spent = elapsed()
    if len(counts) != len(starts) or not counts:
        raise ValueError("missing core accounting")
    for path in Path(".").glob("hit*.aag"):
        start = starts[int(path.name[3:].split("-")[0])]
        stamp, graph = path.read_text().split("\n",1)
        accepted.append((start+float(stamp), graph))
    return spent, sum(counts), accepted


def solve(spec, data):
    runtime = spec["seconds"]
    if spec["solver"] == "full_function":
        start = cpu()
        subprocess.run(["./solver",str(spec["seed"]),"hit",str(runtime)], input=data,
                       check=True, stderr=subprocess.PIPE)
        spent = cpu() - start
        hits = []
        for path in Path(".").glob("hit*.custom"):
            stamp, graph = path.read_text().split("\n",1)
            hits.append((float(stamp),graph))
        return spent, None, hits
    return optimize(data, spec, runtime)


if __name__ == "__main__":
    args = json.loads(sys.argv[1])
    if sys.argv[2] == "compile":
        build(args["solver"], args["compiler"])
    else:
        wall = time.monotonic()
        seconds, candidates, trace = solve(args, sys.stdin.buffer.read())
        files = {f:hashlib.sha256(Path(f).read_bytes()).hexdigest()
                 for f in ("solver.cpp", "solver", "environment/polish.py")}
        print(json.dumps(dict(seconds=seconds, wall=time.monotonic()-wall, candidates=candidates, files=files,
                              events=sorted(trace)),allow_nan=False))
