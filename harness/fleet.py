"""One approved fleet round. Control actions never issue an implicit next round."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from collections import defaultdict

from harness import fleet_policy as f, fleet_study as study, fleet_dispatch as pool
from harness import fleet_worker as worker, research as r, diagnosis, slots, codex_quota
from harness.common import read, dump
from harness.research import require, sha
from harness.research_runtime import digest


def inspect_node():
    host = os.uname().nodename.split(".")[0]
    candidates = f.settings()["nodes"][host]
    ready = []
    loads = {}
    if f.available(host,candidates):
        loads = f.busy(candidates)
        for slot in candidates:
            if loads[slot] < f.settings()["max_busy"]:
                _,profile = f.session(r.PRIVATE,host,slot,["probe"])
                try:
                    with slots.reserve(profile,slot):
                        ready.append(slot)
                except RuntimeError:
                    continue
    print(json.dumps(dict(pin=diagnosis.pin(), loads=loads, ready=ready, time=time.time())))


def outer(root,reg,h,cfg):
    require(not h["stages"] and not h["reviews"], "spent outer opportunity")
    dev = pool.completed(root,reg,h,"development")
    role = "outer"
    reserve = reg["fleet"]["quota"]["outer"]
    host,slot = cfg["host"],cfg["cpusets"][0]
    require(os.sched_getaffinity(0)==slots._cores(slot), "wrong outer slot")
    order = study.stage(reg,"development")["order"]
    job,part = study.packet(root,reg,h,role,host,slot,role,order,reserve)
    delivery = root/"development"
    if not delivery.exists():
        listing = r.data.handoff(delivery,dev)
        dump(root/"exposure.json",listing)
        dump(root/"development-proof.json",dict(delivery=r.trees.content_hash(delivery,reg["plan"]["workspace"]),
                                               exposure=sha(root/"exposure.json")))
    proof = read(root/"development-proof.json")
    require(proof["delivery"]==r.trees.content_hash(delivery,reg["plan"]["workspace"])
            and proof["exposure"]==sha(root/"exposure.json"),"development handoff changed")
    job["research"].update(development_sha256=proof["delivery"],exposure_sha256=proof["exposure"])
    work = study.stage_packet(root,reg,job,part)
    packet = work/"packet"
    folder = work/role
    if worker.work(packet,"prepare",sha(packet/"job.json")) == os.EX_TEMPFAIL:
        return os.EX_TEMPFAIL
    batch = read(folder/"batch.json")
    if (folder/"run").exists():
        row = r.outer.audit(folder/"run",batch)
    else:
        if not f.guard(root,reg["epoch"],reserve) or not codex_quota.record(folder,batch):
            return os.EX_TEMPFAIL
        dump(folder/"progress.json",dict(halted=False))
        try:
            row = r.outer.execute(folder/"run",batch,delivery,folder/"candidate")
        finally:
            codex_quota.record(folder,batch,outstanding=0)
    stage = dict(name=str(folder.relative_to(root)),role=role,order=order,split="development",
                 snapshot=reg["inherited"])
    result = dict(stage=stage,checks=sha(folder/"checks.json"),delivery=row["candidate_sha256"],
                  evidence=sha(folder/"run/run.json"),cost=r.cost(folder,batch,[row]),
                  quota=sha(folder/"codex-quota.jsonl"))
    dump(folder/"proposal.json",dict(parent=reg["inherited"],candidate_sha256=result["delivery"],
          development_sha256=proof["delivery"],cost=result["cost"],delivery_error=row.get("delivery_error")))
    h["stages"].append(result)
    dump(root/"history.json",h)


def outer_check(root,h):
    result, = h["stages"]
    path = root/result["stage"]["name"]
    row = r.outer.audit(path/"run",read(path/"batch.json"))
    require(result["checks"]==sha(path/"checks.json") and result["evidence"]==sha(path/"run/run.json")
            and result["quota"]==sha(path/"codex-quota.jsonl")
            and result["delivery"]==row["candidate_sha256"], "changed delivery")


def lock(root,reg,h,disclosures):
    require(not (root/"analysis-lock.json").exists() and len(h["reviews"])==1, "invalid lock point")
    outer_check(root,h)
    for split in ("development","heldout"):
        pool.completed(root,reg,h,split)
    leaks=read(disclosures)
    families={x["family"] for x in reg["index"]["heldout"].values()}
    require(isinstance(leaks,list) and set(leaks)<=families,"invalid disclosure")
    dump(root/"analysis-lock.json",dict(history=digest(h),excluded=leaks,fixed=reg["fixed"],
                                       admission=sha(root/"admission.jsonl")))


def report(root,reg,h):
    locked=read(root/"analysis-lock.json")
    require(locked["history"]==digest(h) and locked["fixed"]==reg["fixed"]
            and locked["admission"]==sha(root/"admission.jsonl"),"analysis lock changed")
    outer_check(root,h)
    costs=[]
    groups=defaultdict(lambda:defaultdict(list))
    for split in ("development","heldout"):
        for folder in pool.completed(root,reg,h,split):
            batch=read(folder/"batch.json")
            spec=batch["research"]
            u,=read(folder/"usage.json")
            cost=r.cost(folder,batch,[u])
            # Account windows overlap across concurrent runs.
            cost["subscription_points"]=None
            costs.append(cost)
            key=u["case"]
            meta=reg["index"][split][key]
            row=dict(snapshot=spec["snapshot"], fixed=reg["fixed"], base=reg["base"], case=key,
                     family=meta["family"], truth=meta["truth"],task=u["task_sha256"],
                     reference=meta["reference"],depth=batch["depth"],repeat=spec["repeat"],
                     passed=u["passed"],ands=u.get("ands"),seconds=u["seconds"],state=u["state"],
                     split=split,host=batch["host"],slot=batch["cpusets"][0],gpu=batch["gpu_status"]["gpus"]["0"]["name"])
            for group in ("all",batch["host"]):
                groups[group][spec["arm"]].append(row)
        if split=="development":
            costs.append(h["stages"][0]["cost"])
    results={}
    for group,arms in groups.items():
        if arms["origin"] or arms["current"]:
            results[group]=r.analysis.compare(arms["origin"],arms["current"],locked["excluded"])
        else:
            results[group]=None
    output=dict(fixed=reg["fixed"],revision=diagnosis.pin(),primary=None,exploratory=results,
                arms=groups["all"],cost=r.analysis.summarize_costs(costs))
    path=root/"round-report.json"
    if path.exists():
        require(digest(read(path))==digest(output),"different replay")
    else:
        dump(path,output)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("node","register","prepare","development","outer",
                                          "review","heldout","lock","report","recover"))
    parser.add_argument("--root",type=Path)
    parser.add_argument("--input",type=Path)
    args=parser.parse_args()
    os.umask(0o077)
    if args.action=="node":
        return inspect_node()
    root=args.root
    diagnosis.check_root(root)
    with slots.batch_lock(r.PRIVATE/"astra-fleet","controller"):
        if args.action=="register":
            diagnosis.check_root(args.input)
            with slots.batch_lock(r.PRIVATE/"research-exposures","register"):
                return study.register(root,args.input)
        reg,h,cfg=study.load(root)
        if args.action=="report":
            return report(root,reg,h)
        require(not (root/"analysis-lock.json").exists(),"sealed")
        if args.action=="recover":
            return pool.recover(root,reg,h,read(args.input))
        require(not h.get("active") and not h["errors"],"incomplete grants")
        if args.action=="prepare":
            return study.draw(root,reg,h,cfg,"heldout" if h["reviews"] else "development")
        if args.action=="development":
            require(not h["stages"],"development ended")
            return pool.dispatch(root,reg,h,"development")
        if args.action=="outer":
            return outer(root,reg,h,cfg)
        if args.action=="review":
            outer_check(root,h)
            decision=read(args.input)
            require(decision["human_solution"] is False, "no human solution")
            return r.review(root,reg,h,decision)
        if args.action=="heldout":
            outer_check(root,h)
            return pool.dispatch(root,reg,h,"heldout")
        return lock(root,reg,h,args.input)


if __name__=="__main__":
    sys.exit(main())
