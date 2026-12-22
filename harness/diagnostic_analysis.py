"""Read complete diagnostic panels without training or invoking a solver."""
import argparse
from collections import Counter, defaultdict
from math import sqrt
import os
from pathlib import Path
import secrets
import random
from statistics import mean, stdev

from harness import diagnostic_cpu as runner
from harness.diagnosis import blocks, digest, dump, load, pin, read, require, sha


def seal(path, value):
    if path.exists():
        require(digest(read(path)) == digest(value), "changed evidence")
    else:
        dump(path, value)


def estimate(values):
    return dict(n=len(values), mean=mean(values) if values else None,
                se=stdev(values)/sqrt(len(values)) if len(values)>1 else None)


def cpu_panel(root, reg, extra):
    plan = reg["plan"]
    folder = root / ("speed" if extra else "cpu")
    batch = read(folder / "batch.json")
    source = read(folder / "summary.json")
    cpu = plan["cpu"]
    frozen = root/"pool/frozen.json"
    require(batch["registration"] == digest(reg) and batch["config"] == cpu
            and batch["pool"] == sha(frozen) and batch["host"] == cpu["host"]
            and batch["meter"] == read(runner.METER)
            and batch["schedule"] == runner.schedule(read(frozen), plan, extra)
            and batch["supplement"] == (sha(root/"approved/decision.json") if extra else None)
            and read(folder/"ready.json")["batch.json"] == sha(folder/"batch.json"),
            "changed CPU registration")
    pairs = {j["graph"]:pair for pair,lane in zip(cpu["slots"],batch["schedule"],strict=True) for j in lane}
    keys = {(job["graph"],job["solver"],job["seed"]):job
            for lane in batch["schedule"] for job in lane}
    long, branches = {}, {}
    cost = Counter()
    for row in source:
        j = row["job"]
        kind = row["kind"]
        seed = j["seed"]
        key = (j["graph"],j["solver"],seed)
        require(kind in ("long","restart") and j["graph"] in pairs and row["cpu"] > 0,
                "unknown run or invalid clock")
        pair = pairs[j["graph"]]
        record = read(folder / ("-".join(map(str,(*key,kind)))) / "run.json")
        raw = record["raw"]
        require(record["cpuset"] == str(pair[0]) and record["sibling"] == pair[1], "different cores")
        require(record["job"] == j and record["batch_sha256"] == digest(batch)
                and row["cpu"] == raw["seconds"] and row["candidates"] == raw["candidates"]
                and row["trace"] == [[e["seconds"],e["ands"]] for e in record["improvements"]],
                "changed CPU summary")
        cost[kind+"_cpu"] += row["cpu"]
        cost[kind+"_setup_cpu"] += record["setup_cpu"]
        cost[kind+"_setup_wall"] += record["setup_wall"]
        require(raw["files"]==batch["builds"][j["solver"]], "changed solver")
        row.update(sibling_busy=record["busy"][str(record["sibling"])], slot=record["cpuset"])
        if kind == "long":
            require(key not in long and keys[key] == j, "unpaired seed")
            status, entry = runner.branch_status(record["improvements"], cpu, batch["meter"])
            require(row["branch"] == ("not_applicable" if extra else status)
                    and row["entry_seconds"] == entry, "changed branch")
            long[key] = row
        else:
            k = key[:2]+(seed-cpu["restart"]["seed_offset"],)
            require(not extra and kind=="restart" and k not in branches and k in keys
                    and j == dict(keys[k],seed=seed), "unexpected branch")
            branches[k] = row
    require(long.keys()==keys.keys() and set(branches)=={k for k,v in long.items()
            if v["branch"]=="restart"}, "incomplete CPU sample")
    return long, branches, cost


def best_at(start, trace, t):
    return min([start]+[n for sec,n in trace if sec<=t])


def crossing(trace, threshold, deadline):
    return next((t for t,n in trace if t<=deadline and n<=threshold),None)


def cpu_report(root, reg, extra):
    p = reg["plan"]
    long, branches, cost = cpu_panel(root,reg,False)
    meter = read(runner.METER)
    require(max(p["cpu"]["checkpoints"]) <= p["cpu"]["seconds"], "late checkpoint")
    counts = Counter(x["branch"] for x in long.values())
    versions = {meter["parent"], meter["supplement"]}
    if extra:
        add, _, extra_cost = cpu_panel(root,reg,True)
        parent = meter["parent"]
        base, more = (read(root/name/"batch.json") for name in ("cpu","speed"))
        require(all(base[k] == more[k] for k in ("commit","host","cpu_model","profile","core","header","guest"))
                and not long.keys() & add.keys() and {x for g,x,s in add} == {meter["supplement"]},
                "incompatible CPU panels")
        require({(g,s) for g,x,s in long if x==parent}=={(g,s) for g,x,s in add}
                and all(long[g,parent,s]["slot"]==v["slot"] for (g,x,s),v in add.items()), "different cores")
        long.update(add)
        cost.update({"additional_"+k:v for k,v in extra_cost.items()})
    cells = defaultdict(list)
    tails = []
    for key,row in long.items():
        graph, solver, seed = key
        curve = row["trace"]
        metrics = {f"best_{t}":best_at(p["start_ands"],curve,t) for t in p["cpu"]["checkpoints"]}
        metrics.update(best=best_at(p["start_ands"],curve,p["cpu"]["seconds"]),
                       candidates_per_cpu=row["candidates"]/row["cpu"] if solver in versions and row["candidates"] is not None else None,
                       sibling_busy=row["sibling_busy"])
        for k in ("target","secondary"):
            sec = crossing(curve,p[k],p["cpu"]["seconds"])
            metrics[k] = int(sec is not None)
            metrics[k+"_time"] = sec
        cells[graph,solver].append(metrics)
        if key in branches:
            branch = branches[key]
            end = p["cpu"]["seconds"]-row["entry_seconds"]
            require(branch["entry_seconds"]==row["entry_seconds"] and row["slot"]==branch["slot"],
                    "restart alignment")
            baseline = p["cpu"]["restart"]["entry_ands"]
            require([row["entry_seconds"],baseline] in curve, "missing common entry")
            tails.append(dict(graph=graph,solver=solver,seed=seed,seconds=end,entry=baseline,
                              long=metrics["best"],restart=best_at(baseline,branch["trace"],end)))
    means = {}
    for k,rows in cells.items():
        require(len(rows)==len(p["cpu"]["seeds"]), "wrong cell size")
        means[k]={x:estimate([r[x] for r in rows if r[x] is not None])["mean"] for x in rows[0]}
    result = {}
    for group in ["all", *p["source_areas"]]:
        graphs = sorted({g for (g,x,_),row in long.items() if group=="all" or row["job"]["arm"]==group})
        solvers = list(dict.fromkeys(x for g,x in means))
        require(len(graphs)==p["graphs_per_source"]*(len(p["source_areas"]) if group=="all" else 1)
                and all((g,x) in means for g in graphs for x in solvers), "missing graph cell")
        arms = {}
        contrasts = {}
        for i,x in enumerate(solvers):
            arms[x]={k:estimate([means[g,x][k] for g in graphs if means[g,x][k] is not None])
                     for k in means[graphs[0],x]}
            for k in ("target","secondary"):
                arms[x][k+"_time"]["reached_per_graph"] = [sum(r[k] for r in cells[g,x]) for g in graphs]
            for y in solvers[:i]:
                contrasts[x+" minus "+y]={k:estimate([means[g,x][k]-means[g,y][k] for g in graphs
                    if None not in (means[g,x][k],means[g,y][k])])
                    for k in ("target","secondary","best","sibling_busy","candidates_per_cpu")
                    if k!="candidates_per_cpu" or {x,y}==versions}
        result[group]=dict(arms=arms,contrasts=contrasts)
    return dict(groups=result,cost=dict(cost),restart_pairs=tails,
                branches=dict(counts),
                cells=[dict(graph=g,solver=x,mean=m,observations=cells[g,x]) for (g,x),m in means.items()])


def sessions(root, reg):
    require(set(reg["plan"]["source_areas"])=={"origin","current"}, "unexpected arms")
    require(list(map(tuple,reg["order"])) == blocks(reg["plan"], reg["seed"]), "invalid complete blocks")
    h = read(root / "behavior.json")
    require(len(h["completed"])==len(reg["order"]) and h["fixed"]==digest(reg)
            and h["cost_review"] == sha(root/"projection.json"), "unverified behavior batch")
    for i, row in enumerate(h["completed"]):
        folder = root / row["name"]
        require(row["name"]==f"session-{i:02d}" and all(sha(folder/k)==v for k,v in row["files"].items()),
                "changed behavior evidence")
        usage, = read(folder/"usage.json")
        require(usage["state"]=="verified", "unaudited session")
        path = folder / usage["label"]
        yield i, usage, path, read(path/"run.json")


def blind(root, reg, revision):
    import re
    seal(root/"blind-version.json", dict(revision=revision, registration=digest(reg), handout="blind"))
    out = root/"blind"
    out.mkdir(mode=0o700,exist_ok=True)
    cfg = reg["plan"]["behavior"]
    tasks=list(sessions(root,reg))
    keyfile = root/"blind-key.json"
    if not keyfile.exists():
        require(not any(out.iterdir()), "missing code table")
        order = list(range(len(tasks)))
        random.SystemRandom().shuffle(order)
        seal(keyfile, {secrets.token_hex():i for i in order})
    key = read(keyfile)
    require(sorted(key.values()) == list(range(len(tasks))) and all(re.fullmatch("[a-f0-9]+",k) for k in key),
            "invalid code table")
    for tag, index in key.items():
        _, _, folder, rec = tasks[index]
        evidence = []
        best = None
        last = rec["start"]
        for call in sorted(rec["calls"],key=lambda x:x["end"]):
            elapsed = call["end"]-rec["start"]
            stalled = call["start"]-last >= cfg["stall_seconds"]
            if call["status"]=="passed":
                require("ands" in call.get("verdict",{}), "missing verified area")
            if call["status"]=="passed" and (best is None or call["verdict"]["ands"]<best):
                best = call["verdict"]["ands"]
                last = call["end"]
            if call["tool"]!="run_python":
                continue
            path = folder/call["id"]/"solver.py"
            require(sha(path)==call["artifacts"]["solver.py"], "changed call")
            code=path.read_text()
            for text in (cfg["neutral"],cfg["reminder"],cfg["note"]):
                code=code.replace(text,"[masked]")
            code=re.sub(r"(?i)\b(environment|pearl|aigwords|aigtools|aigsearch|aigblocks)\b", "module", code)
            evidence.append(dict(t=elapsed, stalled=stalled, executed=call["status"]=="executed", code=code))
        seal(out/(tag+".json"),evidence)
    seal(root/"blind-digest.json",dict(key=digest(key), files={k:sha(out/(k+".json")) for k in key}))


def effects(rows, fields):
    output={}
    for field in fields:
        out = {k:[] for k in ("environment","reminder","interaction","reminder_origin","reminder_current")}
        for block in rows:
            a,b,c,d=[block[k][field] for k in ("origin-neutral","origin-reminder","current-neutral","current-reminder")]
            if None in (a,b,c,d):
                continue
            out["environment"].append((c+d-a-b)/2)
            out["reminder"].append((b+d-a-c)/2)
            out["interaction"].append((d-c)-(b-a))
            out["reminder_origin"].append(b-a)
            out["reminder_current"].append(d-c)
        output[field]={k:dict(estimate(v),dropped=len(rows)-len(v),positive=sum(x>0 for x in v),negative=sum(x<0 for x in v))
                       for k,v in out.items()}
    return output


def validate_tags(entries, labels):
    strategies = {"structured", "general", "local", "restart", "other", "uncertain"}
    require(isinstance(labels, dict) and set(labels)=={"strategies","custom","modified","post_stall"},
            "unexpected label set")
    for key,field in labels.items():
        require(isinstance(field,dict) and (set(field) <= strategies if key=="strategies"
                else set(field) <= {"evidence","uncertain"}), "invalid annotation")
        for name, refs in field.items():
            require(isinstance(refs,list) and refs and all(type(i) is int and 0<=i<len(entries)
                    and (name=="uncertain" or entries[i]["executed"])
                    and (key!="post_stall" or entries[i]["stalled"]) for i in refs),
                    "missing behavioral evidence")


def behavior_report(root,reg,revision):
    require((root/"blind-digest.json").is_file(), "run blind and tag the hand-out first")
    require(read(root/"blind-version.json")==dict(revision=revision, registration=digest(reg), handout="blind"),
            "changed blind version")
    key = read(root/"blind-key.json")
    receipt = read(root/"blind-digest.json")
    require(digest(key)==receipt["key"], "changed code table")
    audit = receipt["files"]
    tags = read(root/"annotations.json")
    require(tags.keys()==key.keys()==audit.keys() and set(key.values())==set(range(len(reg["order"])))
            and len(key)==len(reg["order"]), "missing labels")
    labels={}
    for tag, index in key.items():
        require(sha(root/"blind"/(tag+".json"))==audit[tag],"changed blind evidence")
        validate_tags(read(root/"blind"/(tag+".json")), tags[tag])
        labels[index]=tags[tag]
    seal(root/"annotation-lock.json",dict(version=sha(root/"blind-version.json"),key=digest(key),audit=digest(audit),labels=digest(tags)))
    p = reg["plan"]
    rows=[{} for _ in range(p["behavior"]["blocks"])]
    n=len(set(map(tuple,reg["order"])))
    for index,u,path,rec in sessions(root,reg):
        arm="-".join(reg["order"][index])
        area=u.get("ands")
        complete = u["token_status"]=="complete"
        rows[index//n][arm]=dict(target=int(area is not None and area<=p["target"]),
            secondary=int(area is not None and area<=p["secondary"]),passed=int(u["passed"]),
            first=u.get("first_ands"),first_seconds=u.get("first_seconds"),best=area,
            best_seconds=u.get("best_seconds"),seconds=u["seconds"],stop=u["stop"],
            cpu=(rec["cgroup"]["usage_usec"]-rec["cgroup_start"]["usage_usec"])/1e6,
            tokens=u.get("total") if complete else None, reasoning=u.get("reasoning") if complete else None,
            token_status=u["token_status"],
            strategy_count=len(labels[index]["strategies"].keys()-{"uncertain"}),annotation=labels[index])
    return dict(blocks=rows,contrasts=effects(rows,("target","secondary","passed","seconds","cpu","tokens")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("action", choices=("cpu","combined","blind","behavior"))
    args = parser.parse_args()
    os.umask(0o077)
    root=args.root
    reg=load(root)
    revision=pin()
    if args.action=="blind":
        blind(root,reg,revision)
    else:
        output = root/(args.action+"-analysis.json")
        require(not output.exists() or read(output)["revision"]==revision, "check out sealed analysis commit")
        result = behavior_report(root,reg,revision) if args.action=="behavior" else cpu_report(root,reg,args.action=="combined")
        seal(output, dict(registration=digest(reg), revision=revision, **result))
