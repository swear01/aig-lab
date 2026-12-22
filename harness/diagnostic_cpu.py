"""Paired CPU replay. Registered inputs, disposable workers and host verification."""
import argparse
import concurrent.futures
import itertools
import json
import math
import os
from pathlib import Path
import random
import socket
import tempfile
import threading
import time
from contextlib import ExitStack

from bench import run, verify
from harness import diagnostic_speed as speed, slots
from harness.diagnosis import (ROOT, check_graph, digest, dump, hashes, load, pin,
                               read, require, sha, structure, trees)
from harness.diagnostic_pool import machine, reserve, sandbox

METER = ROOT / "configs/diagnostic/meter.json"
GUEST = Path(__file__).with_name("diagnostic_guest.py")


def convert(raw, plan, custom):
    """8-output task -> identical 7-output search problem, only after checking PO7."""
    ins, outs, gates = verify._parse(raw)
    n = plan["inputs"]
    require(ins == list(range(1, n+1)) and len(outs) == plan["outputs"] and outs[-1] == 0
            and list(gates) == list(range(n+1, n+1+len(gates)))
            and all(max(a,b)//2 < i for i,(a,b) in gates.items()), "not a dense constant-padded task")
    if custom:
        lines = [" ".join(map(str, [len(gates), *outs[:-1]])), *[f"{a} {b}" for a,b in gates.values()]]
    else:
        lines = [f"aag {n+len(gates)} {n} 0 {len(outs)-1} {len(gates)}",
                 *map(str, [*(2*i for i in ins), *outs[:-1]]),
                 *[f"{2*i} {a} {b}" for i,(a,b) in gates.items()]]
    return ("\n".join(lines)+"\n").encode()


def recover(data, plan, custom):
    n, m = plan["inputs"], plan["outputs"]
    if custom:
        header, *rows = data.splitlines()
        k, *outputs = map(int, header.split())
        require(len(outputs) == m-1 and k == len(rows), "custom shape")
        lines = [f"aag {n+k} {n} 0 {m} {k}", *map(str,range(2,2*n+1,2)), *map(str,outputs), "0",
                 *[f"{2*i} {row}" for i,row in enumerate(rows,n+1)]]
    else:
        ins, outputs, gates = verify._parse(data.encode())
        require(len(ins)==n and len(outputs)==m-1, "core shape")
        lines = [f"aag {max([*ins,*gates])} {n} 0 {m} {len(gates)}",
                 *map(str, [*(2*i for i in ins), *outputs, 0]),
                 *[f"{2*i} {a} {b}" for i,(a,b) in gates.items()]]
    return ("\n".join(lines)+"\n").encode()


def pool(root, reg):
    path = root / "pool"
    frozen = read(path/"frozen.json")
    require(frozen["batch"] == sha(path/"batch.json") and frozen["attempts"] == sha(path/"attempts.jsonl")
            and read(path/"batch.json")["registration"] == digest(reg), "changed generation")
    plan = reg["plan"]
    truth = (root/"bundle/truth").read_bytes()
    seen = set()
    for arm in plan["source_areas"]:
        graphs = frozen["graphs"][arm]
        require(len(graphs)==plan["graphs_per_source"] and graphs[0]["sha256"] ==
                sha(root/"bundle"/(arm+"-original.aag")), "source coverage")
        for i, item in enumerate(graphs):
            require(item["file"] == f"{arm}-{i}.aag" and
                    item["sha256"] == sha(path/item["file"]), "changed graph")
            raw = (path/item["file"]).read_bytes()
            graph = structure(raw, plan["operand_bits"])
            require(graph == item["structure"] and graph not in seen and
                    check_graph(raw, truth, plan)["ands"] == plan["start_ands"], "invalid graph")
            seen.add(graph)
            for custom in (False, True):
                wire = convert(raw, plan, custom)
                require(verify._parse(recover(wire.decode(), plan, custom)) == verify._parse(raw),
                        "adapter round trip failed")
    return frozen


def schedule(frozen, plan, supplement):
    cpu = plan["cpu"]
    rng = random.Random(cpu["order_seed"])
    meter = read(METER)
    lanes = [[] for _ in cpu["slots"]]
    for arm in plan["source_areas"]:
        for index, graph in enumerate(frozen["graphs"][arm]):
            solvers = cpu["solvers"]
            for solver, seed in itertools.product(solvers, cpu["seeds"]):
                lanes[index % len(lanes)].append(dict(graph=graph["file"], solver=solver, seed=seed,
                                                     arm=arm, structure=graph["structure"]))
    for lane in lanes:
        rng.shuffle(lane)
    if supplement:
        return [[dict(j, solver=meter["supplement"]) for j in lane if j["solver"]==meter["parent"]]
                for lane in lanes]
    return lanes


def core(root):
    return speed.instrument((root/"bundle/environment/pearl.cpp").read_text())


def stage(docker, name, root, reg, spec, candidate=None):
    began = time.monotonic()
    bundle = root/"bundle"
    policy = reg["policy"]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        files = Path(tmp)
        (files/"solver.cpp").write_text(candidate if candidate is not None else core(root))
        (files/speed.HEADER.name).write_bytes(speed.HEADER.read_bytes())
        if spec["solver"] == "full_function":
            for file in ("s.cpp", "derive.py"):
                (files/file).write_bytes((bundle/file).read_bytes())
        rows = trees._tree(files, policy)
    # Stage sources in a directory, then copy them to the ephemeral work directory.
    limit = spec["preflight_seconds"]
    trees._exec(docker,name,time.monotonic()+limit,policy,"stage",
                {"environment":trees._tree(bundle/"environment",policy), "build":rows})
    run.checked([*docker,"exec",name,"python3","-I","-B","-c",
                 "from pathlib import Path\nfor p in Path('build').iterdir():p.rename(p.name)"],limit)
    cmd = [*docker,"exec","-i",name,"python3","-B","-c",GUEST.read_text(),json.dumps(spec)]
    run.checked([*cmd,"compile"],limit)
    return cmd, time.monotonic()-began


def controls(plan, solver, seed, seconds):
    cpu = plan["cpu"]
    require(cpu["jobs"] == 1, "only single-worker calls are comparable")
    use_abc = None if solver == "full_function" else read(METER)["abc_modes"][solver]
    return dict(solver=solver, seed=seed, seconds=seconds, compiler=cpu["compiler"], use_abc=use_abc,
                jobs=cpu["jobs"],depth=plan["depth"],preflight_seconds=cpu["preflight_seconds"])


def timed(docker, name, cmd, batch, spec, data):
    cpu = batch["config"]
    slot = run.checked([*docker, "inspect", "--format", "{{.HostConfig.CpusetCpus}}", name],
                       cpu["preflight_seconds"]).stdout.decode().strip()
    def usage():
        return slots.measure(docker, name, time.monotonic()+cpu["preflight_seconds"],batch["profile"],slot)["usage_usec"]
    start = usage()
    result = json.loads(run.checked([*cmd,"solve"],cpu["wall_guard_seconds"],input_data=data).stdout)
    charged = (usage()-start)/1e6
    tol = cpu["clock_tolerance_seconds"]
    require(-batch["meter"]["timer_resolution"] <= result["seconds"]-spec["seconds"] <= tol and
            abs(charged-result["seconds"]) <= tol+batch["meter"]["time_guard_margin"],
            "CPU timer outside tolerance")
    result["cgroup_seconds"] = charged
    result["before_usec"] = start
    return result


def verify_curve(result, spec, start, plan, truth):
    best = check_graph(start,truth,plan)["ands"]
    trace = []
    for t, graph in result["events"]:
        require(math.isfinite(t) and 0 <= t <= result["seconds"], "invalid event time")
        raw = recover(graph,plan,spec["solver"]=="full_function")
        v = verify.verify(raw, truth, dimensions=(plan["inputs"], plan["outputs"]))
        require(v["equivalent"], "inequivalent output")
        if t <= spec["seconds"] and v["depth"] <= plan["depth"] and v["ands"] < best:
            best = v["ands"]
            trace.append(dict(seconds=t, ands=best, depth=v["depth"], data=raw.decode()))
    return trace


def sample(path, root, reg, batch, pair, job, start, duration, candidate):
    path.mkdir()
    plan = reg["plan"]
    spec = controls(plan,job["solver"],job["seed"],duration)
    truth = (root/"bundle/truth").read_bytes()
    wire = convert(start,plan,job["solver"]=="full_function")
    with sandbox(path,batch,pair) as (docker,name,record):
        cmd, record["setup_wall"] = stage(docker,name,root,reg,spec,candidate)
        before = ticks()
        result = timed(docker,name,cmd,batch,spec,wire)
        after = ticks()
        record.update(slot_type="P", busy=utilization(before,after,pair),
                      ticks={str(i):[a-b for a,b in zip(after[i],before[i])] for i in pair},
                      setup_cpu=(result["before_usec"]-record["start"]["usage_usec"])/1e6)
        require(result["files"]==batch["builds"][spec["solver"]], "guest build mismatch")
    trace = verify_curve(result,spec,start,plan,truth)
    record.update(solver_candidates_per_cpu=result["candidates"]/result["seconds"] if result["candidates"] is not None else None,
                  job=job, spec=spec, start_sha256=run.digest(start), raw=result,
                  improvements=trace, batch_sha256=digest(batch))
    dump(path/"run.json",record)
    return record


def run_trace(docker, name, batch, material, seed, data, depth):
    cmd = [*docker,"exec","-i","-e",f"AIG_TRACE_STEPS={material['trace_steps']}",name,
           "./solver",str(depth),"0",str(seed)]
    result = run.checked(cmd, batch["meter"]["trace_timeout"], input_data=data)
    # Trace stderr stays separate from the candidate stdout.
    steps = sum(row.startswith(b"S ") for row in result.stderr.splitlines())
    proposals = sum(row.startswith(b"C ") for row in result.stderr.splitlines())
    # Include the serialized post-step graph following every S record in the trace hash.
    require(steps == material["trace_steps"] and proposals > 0, "incomplete candidate trace")
    return result.stdout, dict(steps=steps, candidates=proposals, trace=run.digest(result.stderr),
                               output=run.digest(result.stdout))


def fixture_truth(data):
    ins, outs, gates = verify._parse(data)
    order, _ = verify._order(ins,outs,gates)
    width = 1 << len(ins)
    mask = (1 << width)-1
    values = {0:0}
    for i, node in enumerate(ins):
        values[node] = sum(((x >> i) & 1) << x for x in range(width))

    def literal(x):
        return values[x >> 1] ^ (mask if x & 1 else 0)
    for node in order:
        a,b = gates[node]
        values[node] = literal(a) & literal(b)
    return b"\n".join(format(literal(x),f"0{width}b").encode() for x in outs)


def preflight(root, out, reg, batch, frozen, candidate):
    plan, cpu = reg["plan"], batch["config"]
    material = read(speed.SPEED)
    independent = {k:v.encode() for k,v in speed.profiles(material).items()}
    graphs = {x["file"]:convert((root/"pool"/x["file"]).read_bytes(),plan,False)
              for values in frozen["graphs"].values() for x in values}
    pair = cpu["slots"][0]
    probes = {}
    builds = {}
    parent, extra = batch["meter"]["parent"],batch["meter"]["supplement"]
    solvers = [parent, extra] if candidate else cpu["solvers"]
    with reserve(batch["profile"], pair):
        for solver in solvers:
            folder = out/("probe-"+solver)
            folder.mkdir()
            spec = controls(plan,solver,material["trace_seeds"][0],batch["meter"]["profile_cpu_seconds"])
            with sandbox(folder,batch,pair) as (docker,name,record):
                cmd, record["setup_wall"] = stage(docker,name,root,reg,spec,candidate if solver==extra else None)
                if solver == "full_function":
                    # The original loader asserts its full-function truth table. Zero iterations.
                    for wire in graphs.values():
                        data = recover(wire.decode(),plan,False)
                        run.checked([*docker,"exec","-i",name,"./solver",str(spec["seed"]),"probe","0"],
                                    cpu["preflight_seconds"], input_data=convert(data,plan,True))
                    # A non-panel, pre-search source checks the custom reader and CPU clock.
                    source = (root/"bundle/origin-start.aag").read_bytes()
                    trial = timed(docker,name,cmd,batch,spec,convert(source,plan,True))
                    verify_curve(trial,spec,source,plan,(root/"bundle/truth").read_bytes())
                    record["timing"] = trial
                else:
                    trial = next(iter(independent.values()))
                    result = timed(docker,name,cmd,batch,spec,trial)
                    require(result["candidates"]>0, "no timed candidates")
                    for _, text in result["events"]:
                        require(verify.verify(text.encode(),fixture_truth(trial))["equivalent"],"bad profile result")
                    record["timing"] = result
                    if candidate:
                        trace = []
                        for data, seed in itertools.product([*independent.values(), *graphs.values()],
                                                            material["trace_seeds"]):
                            output, event = run_trace(docker,name,batch,material,seed,data,plan["depth"])
                            require(verify.verify(output,fixture_truth(data))["equivalent"], "invalid fixed-step output")
                            trace.append(dict(seed=seed,input=run.digest(data),**event))
                        record["trace"] = trace
                        probes[solver] = trace
            timing = record["timing"]
            record["setup_cpu"] = (timing["before_usec"]-record["start"]["usage_usec"])/1e6
            builds[solver] = timing["files"]
            if solver != "full_function":
                src = candidate if solver == extra else core(root)
                require(builds[solver]["solver.cpp"]==run.digest(src.encode()), "core mismatch")
            dump(folder/"checks.json",record)
    if candidate:
        require(probes[parent]==probes[extra], "algorithm change, not a pure speed comparison")
    return builds


def accepted(root):
    path = root/"approved"
    review = read(path/"decision.json")
    require(review["pure_implementation"] is True and review["source"]==sha(path/"pearl.cpp")
            and review["parent"]==run.digest(core(root).encode()) and review["header"]==sha(speed.HEADER),
            "unapproved rewrite")
    code = (path/"pearl.cpp").read_text()
    for hook in ("meter::candidate(", "meter::improvement(", "meter::state(", "meter::candidates",
                 "meter::cpu()", "meter::fixed"):
        require(code.count(hook)==core(root).count(hook), "changed metering")
    return code


def ticks():
    lines = Path("/proc/stat").read_text().splitlines()
    return {int(row[0][3:]):list(map(int,row[1:9])) for row in map(str.split,lines)
            if row[0].startswith("cpu") and row[0][3:].isdigit()}


def utilization(before, after, cores):
    busy = {}
    for i in cores:
        diff = [a-b for a,b in zip(after[i],before[i])]
        busy[str(i)] = 1-(diff[3]+diff[4])/sum(diff) if sum(diff)>0 else None
    return busy


def idle(cpu, meter):
    before = ticks()
    threading.Event().wait(meter["idle_sample_seconds"])
    busy = utilization(before, ticks(), sum(cpu["slots"],[]))
    require(None not in busy.values() and max(busy.values()) <= meter["max_busy_fraction"],"busy CPU pair")
    return busy


def branch_status(events, cpu, meter):
    entry = cpu["restart"]["entry_ands"]
    hit = next((x for x in events if x["ands"] <= entry), None)
    if not hit:
        return "not_reached", None
    if hit["ands"] < entry:
        return "skipped", hit["seconds"]
    if cpu["seconds"]-hit["seconds"] < meter["branch_min_seconds"]:
        return "too_late", hit["seconds"]
    return "restart", hit["seconds"]


def prepare(root, reg, frozen, out, candidate):
    batch = machine(root,reg)
    batch.update(meter=read(METER),pool=sha(root/"pool/frozen.json"),guest=sha(GUEST),
                 core=run.digest(core(root).encode()),header=sha(speed.HEADER),
                 supplement=sha(root/"approved/decision.json") if candidate else None,
                 schedule=schedule(frozen,reg["plan"],bool(candidate)))
    out.mkdir()
    batch["builds"] = preflight(root,out,reg,batch,frozen,candidate)
    dump(out/"batch.json",batch)
    dump(out/"ready.json",hashes(out))


def replay(path, root, batch, spec, start, job, truth, plan, pair):
    rec=read(path/"run.json")
    require(rec["spec"]==spec and rec["job"]==job and rec["batch_sha256"]==digest(batch)
            and rec["start_sha256"]==run.digest(start) and rec["sibling"]==pair[1]
            and rec["cpuset"]==str(pair[0]), "changed sample")
    for phase in ("start","end"):
        slots.validate_cgroup(rec[phase],batch["profile"],str(pair[0]))
    raw=rec["raw"]
    require(raw["files"]==batch["builds"][spec["solver"]], "changed guest build")
    tol=plan["cpu"]["clock_tolerance_seconds"]
    require(-batch["meter"]["timer_resolution"]<=raw["seconds"]-spec["seconds"]<=tol and
            abs(raw["seconds"]-raw["cgroup_seconds"])<=tol+batch["meter"]["time_guard_margin"]
            and rec["improvements"]==verify_curve(raw,spec,start,plan,truth), "changed timeline")
    return rec


def dispatch(root, out, reg, frozen, candidate, args):
    batch=read(out/"batch.json")
    plan=reg["plan"]
    cpu=plan["cpu"]
    ready=read(out/"ready.json")
    require(batch["commit"]==pin() and socket.gethostname().split(".")[0]==batch["host"]==cpu["host"]
            and batch["registration"]==digest(reg) and batch["pool"]==sha(root/"pool/frozen.json")
            and batch["config"]==cpu and batch["meter"]==read(METER)
            and batch["guest"]==sha(GUEST) and batch["header"]==sha(speed.HEADER)
            and batch["schedule"]==schedule(frozen,plan,bool(candidate))
            and batch["supplement"]==(sha(root/"approved/decision.json") if candidate else None)
            and all(sha(out/k)==v for k,v in ready.items()) and "batch.json" in ready, "changed CPU batch")
    require(batch["schedule"] and all("probe-"+solver+"/checks.json" in ready
            for solver in ((batch["meter"]["parent"],batch["meter"]["supplement"]) if candidate else cpu["solvers"])), "missing checks")
    require(all(read(out/("probe-"+solver)/"checks.json")["timing"]["files"]==build
                for solver,build in batch["builds"].items()), "changed build evidence")
    require(reg["image"]["config_digest"]==batch["identity"]["config_digest"] and
            batch["profile"]==read(ROOT/cpu["resources"]), "changed resources")
    truth=(root/"bundle/truth").read_bytes()
    stop=threading.Event()
    branch=cpu["restart"]

    def lane(pair, jobs):
        def attempt(job,start,duration,kind):
            key=f"{job['graph']}-{job['solver']}-{job['seed']}-{kind}"
            path=out/key
            spec=controls(plan,job["solver"],job["seed"],duration)
            if (path/"run.json").exists():
                return replay(path,root,batch,spec,start,job,truth,plan,pair)
            require(args.action=="run","missing sample")
            if path.exists():
                require(key in args.recover and len(list(out.glob("aside-"+key+"-*")))<cpu["retry_limit"],
                        "explicit infrastructure recovery required")
                path.rename(out/("aside-"+key+"-"+str(time.time_ns())))
            try:
                return sample(path,root,reg,batch,pair,job,start,duration,candidate)
            except BaseException as error:
                stop.set()
                if path.is_dir():
                    dump(path/"failure.json",dict(error=type(error).__name__,reason=str(error)[:500],job=job,
                                                  spec=spec, pair=pair, time=time.time()))
                raise
        stats=[]
        for job in jobs:
            if stop.is_set():
                break
            data=(root/"pool"/job["graph"]).read_bytes()
            base=attempt(job,data,cpu["seconds"],"long")
            status, offset = branch_status(base["improvements"],cpu,batch["meter"])
            stats.append((base,"long","not_applicable" if candidate else status,offset))
            if candidate or stop.is_set():
                continue
            if status=="restart":
                first=next(x for x in base["improvements"] if x["ands"]==branch["entry_ands"])
                alt=dict(job,seed=job["seed"]+branch["seed_offset"])
                resumed=attempt(alt,first["data"].encode(),cpu["seconds"]-offset,"restart")
                stats.append((resumed,"restart",status,offset))
        return stats

    with ExitStack() as stack:
        if args.action=="run":
            for pair in cpu["slots"]:
                for c in pair:
                    require(slots._siblings(c)==set(pair),"changed CPU pair")
                stack.enter_context(reserve(batch["profile"],pair))
            dump(out/("admission-"+str(time.time_ns())+".json"),idle(cpu,batch["meter"]))
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(cpu["slots"])) as pool:
            futures=[pool.submit(lane,pair,jobs) for pair,jobs in zip(cpu["slots"],batch["schedule"],strict=True)]
            for f in concurrent.futures.as_completed(futures):
                if f.exception():
                    stop.set()
                    f.result()
            records=[x for f in futures for x in f.result()]
    summary=[dict(job=x["job"],kind=kind,branch=status,entry_seconds=offset,cpu=x["raw"]["seconds"],candidates=x["raw"]["candidates"],
                  trace=[(e["seconds"],e["ands"]) for e in x["improvements"]]) for x,kind,status,offset in records]
    require(sum(x["kind"]=="long" for x in summary)==sum(map(len,batch["schedule"])),"incomplete batch")
    path=out/"summary.json"
    if path.exists():
        require(read(path)==json.loads(json.dumps(summary)), "audit mismatch")
    else:
        dump(path,summary)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("action",choices=["prepare","run","audit"])
    parser.add_argument("--supplement",action="store_true")
    parser.add_argument("--recover",action="append",default=[])
    args=parser.parse_args()
    os.umask(0o077)
    root=args.root
    reg=load(root)
    frozen=pool(root,reg)
    candidate=accepted(root) if args.supplement else None
    out=root/("speed" if args.supplement else "cpu")
    with slots.batch_lock(root,"measure"):
        if args.action=="prepare":
            return prepare(root,reg,frozen,out,candidate)
        dispatch(root,out,reg,frozen,candidate,args)


if __name__=="__main__":
    main()
