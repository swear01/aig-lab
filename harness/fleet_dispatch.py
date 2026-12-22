"""Single-writer controller. Workers receive only one arm, never the draw or global journal."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import tempfile
import time
import traceback

from harness import fleet_policy as f, fleet_study as study, fleet_worker as worker
from harness import research as r, slots, audit
from harness.common import read, dump, ROOT
from harness.research import require, sha


def command(host, cmd):
    if host == f.settings()["controller"]:
        return ["bash","-c",cmd]
    return ["ssh","-T","-o","BatchMode=yes","-o","ConnectTimeout="+str(f.settings()["ssh_connect_seconds"]),
            host,cmd]


def shell(host, slot, module, *args):
    prefix = ("set -eu; umask 077; export AIG_HOST_1=$(hostname -s) GIT_OPTIONAL_LOCKS=0 PYTHONDONTWRITEBYTECODE=1; "
              "unset OPENAI_API_KEY OPENAI_API_KEY_SWEAR OPENAI_API_KEY_LAB CODEX_API_KEY; cd ")
    return command(host,prefix+shlex.quote(str(ROOT))+"; exec "+shlex.join(
        ["taskset","-c",slot,read(r.BATCH)["python"],"-B","-m",module,*map(str,args)]))


def check_node(host):
    slots = f.settings()["nodes"][host]
    result = subprocess.run(shell(host,slots[0],"harness.fleet","node"), capture_output=True, check=True)
    return json.loads(result.stdout)


def send(work, host):
    if host == f.settings()["controller"]:
        return
    # Only operator-created packet paths and a verified frozen snapshot are sent.
    path = shlex.quote(str(work))
    with tempfile.TemporaryFile(dir=work.parent) as payload:
        with tarfile.open(fileobj=payload,mode="w") as archive:
            for part in ("packet","store"):
                archive.add(work/part,arcname=part)
        payload.seek(0)
        cmd = f"""set -eu; umask 077; dir={path}
        mkdir -p "$(dirname "$dir")"
        if test -d "$dir"; then cat >/dev/null; exit 0; fi
        temp=$(mktemp -d "$dir.partial.XXXXXXXX")
        trap 'rm -rf -- "$temp"' EXIT
        tar -xf - -C "$temp" --no-same-owner -p
        mv -T "$temp" "$dir"
        trap - EXIT """
        subprocess.run(command(host,cmd),stdin=payload,check=True)


def collect(work, job):
    folder = work/job["name"]
    if job["host"] != f.settings()["controller"] and not folder.exists():
        cmd = shlex.join(["tar","-C",str(work),"-cf","-",job["name"]])
        with tempfile.TemporaryFile(dir=work) as payload, tempfile.TemporaryDirectory(dir=work) as tmp:
            subprocess.run(command(job["host"],cmd),stdout=payload,check=True)
            payload.seek(0)
            with tarfile.open(fileobj=payload) as archive:
                archive.extractall(tmp, filter="data")
            (Path(tmp)/job["name"]).rename(folder)
    return folder


def receipt(root, reg, job):
    work = root/"jobs"/job["name"]
    folder = work/job["name"]
    cfg, profile = f.session(work,job["host"],job["slot"],job["order"])
    batch = worker.verify(folder,job,cfg,profile)
    spec = job["research"]
    part = r.generator.location(root,study.stage(reg,spec["split"]))
    r.check_inputs(folder, reg, dict(spec,order=job["order"]), batch)
    rows = audit.audit(folder,part/"truth")
    require(len(rows)==1 and rows[0]["state"]=="verified" and rows==read(folder/"usage.json"),
            "independent replay failed")
    row, = rows
    require(not row["provider_retry_exhausted"], "provider failure")
    log = [json.loads(line) for line in (folder/"codex-quota.jsonl").read_text().splitlines()]
    before = [x for x in log if x["allowed"] and x["time"] <= read(folder/row["label"]/"run.json")["start"]]
    require(before and f.capacity(before[-1],reg["epoch"],reg["fleet"]["quota"],job["minimum"]),
            "invalid admission receipt")
    require(read(folder/"smoke-passed.json")["batch_sha256"]==sha(folder/"batch.json"),
            "missing first proof")
    files = ["usage.json","batch.json","checks.json","smoke-passed.json","codex-quota.jsonl",
             row["label"]+"/run.json"]
    return dict(files={k:sha(folder/k) for k in files},retry=row["provider_retry_attempts"],
                quota_ok=len(log)>1 and all(x["allowed"] for x in log[log.index(before[-1]):]) and f.capacity(log[-1],reg["epoch"],
                            reg["fleet"]["quota"],0))


def invoke(root,reg,job,action,reserved=None):
    work = root/"jobs"/job["name"]
    packet = work/"packet"
    if action=="prepare":
        send(work,job["host"])
    cmd = shell(job["host"],job["slot"],"harness.fleet_worker",packet,action,sha(packet/"job.json"))
    if reserved is not None:
        # SSH commands are passed as one quoted remote shell string.
        cmd[-1] += " --reserved "+str(int(reserved))
    with (work/(action+".log")).open("ab") as stream:
        proc = subprocess.run(cmd,stdout=stream,stderr=subprocess.STDOUT)
    if proc.returncode == os.EX_TEMPFAIL:
        return None
    proc.check_returncode()
    if action=="prepare":
        return True
    collect(work,job)
    return receipt(root,reg,job)


def units(reg,h,split):
    cases = study.stage(reg,split)["order"]
    for i,case in enumerate(cases):
        arms = ["development"] if split=="development" else f.pair_order(i,reg["reverse"])
        yield case, arms


def assignment(root,reg,h,case,arm,arms):
    host, slot = h["placements"][case]
    key = case+"-"+arm
    name = key+"-"+str(h["attempts"].get(key,0))
    reserved = (len(arms)-arms.index(arm))*reg["fleet"]["quota"]["inner"]
    return study.packet(root,reg,h,name,host,slot,arm,[case],reserved)


def completed(root,reg,h,split):
    result = []
    for case,arms in units(reg,h,split):
        for arm in arms:
            key = case+"-"+arm
            job,_ = assignment(root,reg,h,case,arm,arms)
            require(key in h["finished"], "incomplete assignment")
            require(receipt(root,reg,job)==h["finished"][key], "altered result")
            result.append(root/"jobs"/job["name"]/job["name"])
    return result


def vacancies(reg,h,split,active,hosts):
    used = {tuple(h["placements"][k]) for k in active}
    blocked = {h["placements"][k.split("-")[0]][0] for k in h["errors"]}
    for case,arms in units(reg,h,split):
        left = [a for a in arms if case+"-"+a not in h["finished"]]
        if not left or case in active:
            continue
        if case in h["placements"]:
            placement = tuple(h["placements"][case])
            if placement in used or placement[0] in blocked or placement not in hosts:
                continue
        else:
            choices = [p for p in hosts if p not in used and p[0] not in blocked]
            if not choices:
                return
            # Rotate by prior assignments rather than by solver success.
            placement = min(choices,key=lambda p:list(h["placements"].values()).count(list(p)))
        yield case, arms, left[0], placement
        used.add(placement)


def dispatch(root,reg,h,split):
    fleet = reg["fleet"]
    history = root/"history.json"
    require(not h.get("active") and not h["errors"], "recover interrupted grants first")
    require(not (root/"analysis-lock.json").exists(), "sealed")
    study.draw(root,reg,h,study.controller(),split)
    hosts = []
    def discover(host):
        try:
            node = check_node(host)
            require(node["pin"]==reg["pin"]["revision"], "worker version mismatch")
            dump(root/("node-"+host+".json"),node)
            hosts.extend((host,s) for s in node["ready"] if (host,s) not in hosts)
        except Exception:
            (root/("offline-"+host+".log")).write_text(traceback.format_exc())
    for host in fleet["nodes"]:
        discover(host)
    require(hosts,"no idle slots")
    if not f.guard(root,reg["epoch"],0):
        return os.EX_TEMPFAIL
    active = h["active"] = {}
    futures = {}
    paused = False
    throttled = h.get("throttled",False)
    expanded = False
    with ThreadPoolExecutor(max_workers=fleet["ramp"][-1]) as pool:
        while True:
            cap = 1 if throttled else f.ramp(fleet,len(h["finished"]))
            if cap == fleet["ramp"][-1] and not expanded:
                expanded = True
                for host in fleet["exclusive_jobs"]:
                    if all(hn != host for hn,_ in hosts):
                        discover(host)
            if not paused:
                observed = json.loads((root/"admission.jsonl").read_text().splitlines()[-1])["snapshot"]
                for case,arms,arm,placement in vacancies(reg,h,split,active,hosts):
                    if len(active)>=cap:
                        break
                    need = (len(arms)-arms.index(arm))*fleet["quota"]["inner"]
                    if not f.capacity(observed,reg["epoch"],fleet["quota"],need+sum(
                            item["points"] for item in active.values())):
                        if not active:
                            paused=True
                        break
                    h["placements"][case] = list(placement)
                    job,part = assignment(root,reg,h,case,arm,arms)
                    key = case+"-"+arm
                    active[case] = dict(key=key,job=job["name"],phase="prepare",points=job["minimum"])
                    dump(history,h)
                    study.stage_packet(root,reg,job,part)
                    futures[pool.submit(invoke,root,reg,job,"prepare")] = job
            if not futures:
                break
            for fut in wait(futures,return_when=FIRST_COMPLETED).done:
                job=futures.pop(fut)
                case, = job["order"]
                info=active[case]
                key=info["key"]
                try:
                    value = fut.result()
                    if value is None:
                        paused=True
                    elif info["phase"]=="prepare":
                        blocked={h["placements"][k.split("-")[0]][0] for k in h["errors"]}
                        if not paused and job["host"] not in blocked:
                            total = sum(x["points"] for x in active.values())
                            if f.guard(root,reg["epoch"],total):
                                info.update(phase="work",reserved=total)
                                dump(history,h)
                                futures[pool.submit(invoke,root,reg,job,"work",total)] = job
                                continue
                            paused=True
                    else:
                        h["finished"][key]=value
                        paused |= not value["quota_ok"]
                        throttled |= bool(value["retry"])
                        h["throttled"]=throttled
                except Exception:
                    h["errors"][key]=info
                    (root/"jobs"/job["name"]/"failure.log").write_text(traceback.format_exc())
                    paused=True
                    info["failed_at"]=time.time()
                del active[case]
                dump(history,h)
    if h["errors"]:
        raise RuntimeError("check infrastructure before recovery")
    if paused:
        return os.EX_TEMPFAIL
    require(all(case+"-"+a in h["finished"] for case,arms in units(reg,h,split) for a in arms),
            "incomplete paired slot is unavailable")
    completed(root,reg,h,split)
    return 0


def recover(root,reg,h,review):
    """A broken transport is not evidence that a model attempt failed."""
    require(review["reason"].strip() and review["reviewer"].strip(), "operator incident required")
    key = review["key"]
    case, arm = key.split("-")
    require(key not in h["finished"], "cannot retry finished work")
    info = h["errors"].get(key,h.get("active",{}).get(case))
    require(info and info["key"]==key, "unknown incident")
    split="development" if arm=="development" else "heldout"
    arms=dict(units(reg,h,split))[case]
    job,_=assignment(root,reg,h,case,arm,arms)
    work=root/"jobs"/job["name"]
    require(info["job"]==job["name"],"different attempt")
    if info["phase"]=="work":
        packet=work/"packet"
        cmd=shell(job["host"],job["slot"],"harness.fleet_worker",packet,"inspect",sha(packet/"job.json"))
        status=subprocess.check_output(cmd,text=True).strip()
        if status=="complete":
            collect(work,job)
            h["finished"][key]=receipt(root,reg,job)
        elif status=="infrastructure":
            n=h["attempts"].get(key,0)
            require(review.get("repaired") is True and n<reg["fleet"]["max_retries"], "retry unavailable")
            collect(work,job)
            h["attempts"][key]=n+1
        else:
            require(status=="unspent","uncertain attempt")
    h.setdefault("incidents",[]).append(dict(review=review, prior=info,time=time.time()))
    h["errors"].pop(key,None)
    h.get("active",{}).pop(case,None)
    dump(root/"history.json",h)
