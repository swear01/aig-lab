"""Register the new study without mutating its ancestor or drawing the final reserve."""
from pathlib import Path
import os
import secrets
import shutil
import tempfile

from bench import run
from harness import research as r, research_generator as gen, fleet_policy as f
from harness.common import read, dump
from harness.research import require, sha
from harness.research_runtime import digest, CONFIG


def controller():
    policy = f.settings()
    host = policy["controller"]
    require(host == os.uname().nodename.split(".")[0] == os.environ["AIG_HOST_1"], "not controller")
    cfg, _ = f.session(r.PRIVATE,host,policy["nodes"][host][0],["registration"])
    return cfg


def register(root, old):
    cfg, fleet = controller(), f.settings()
    plan = read(CONFIG/"plan.json")
    previous = read(old/"registration.json")
    history = read(old/"history.json")
    lock = read(old/"analysis-lock.json")
    base = cfg["image"]["config_digest"]
    policy = plan["workspace"]
    require(previous["fixed"] == digest({k:v for k,v in previous.items() if k!="fixed"}) == history["fixed"]
            and lock["primary"] == history["snapshots"][-1]
            and previous["base"] == base and previous["plan"]["system"] == plan["system"]
            and previous["pin"]["codex"] == r.pinned(cfg)["codex"]
            and lock["history"] == digest(history) and lock["snapshots"] == history["snapshots"]
            and lock["origin"] == previous["start"] == history["snapshots"][0]
            and all(not row["human_solution"] for row in history["reviews"]), "ineligible prior study")
    current = history["snapshots"][-1]
    require(current != previous["start"] and any(x["action"]=="approve" and x["snapshot"]==current
            for x in history["reviews"]), "missing approved pair")
    require(sha(old/"manifest.json")==previous["manifest_sha256"]
            and sha(old/"image.json")==previous["image_sha256"], "ancestor manifests changed")
    settings = gen.settings()
    require(len(settings["families"]) == fleet["test_manifest"]["templates"]
            and len(settings["widths"]) == fleet["test_manifest"]["widths"], "unverified template set")
    exposure = read(old/"manifest.json")
    held = fleet["pairs"]+fleet["final_reserve"]
    layout = dict(heldout_cases=held,iterations=1,stream=dict(development_per_round=fleet["development"],
                  evaluation_per_round=fleet["pairs"],final_cases=fleet["final_reserve"]))
    panels, spec = gen.layout(layout, exposure, r.PRIVATE/".research-exposures.json")
    require(len(spec["heldout"]) == held + settings["reserve_families"], "insufficient family reserve")
    # Freeze separate pools, not even the evaluation fallback may consume the final families.
    reserve = spec["heldout"][:fleet["final_reserve"]]
    spec["heldout"] = spec["heldout"][fleet["final_reserve"]:]
    docker = ["docker","--config",str(root/".docker"),"--host",run.docker_endpoint()]
    actual = r.identity.verify_image(docker,cfg["image"])
    epoch = f.windows(f.snapshot(r.PRIVATE))
    with tempfile.TemporaryDirectory(dir=r.PRIVATE) as temp:
        path = Path(temp)/root.name
        path.mkdir(mode=0o700)
        origin = r.trees.freeze(CONFIG/"start",path/"store",base,policy)
        require(origin == previous["start"], "neutral baseline changed")
        r.trees.verify(old/"store",current,base,policy)
        require(r.trees.freeze(old/"store"/current/"files",path/"store",base,policy)==current, "snapshot drift")
        shutil.copyfile(old/"image.json",path/"image.json")
        dump(path/"verified-image.json",actual)
        reg = dict(plan=plan, fleet=fleet, pin=r.pinned(cfg), base=base, actual=actual, start=origin,
                   inherited=current, ancestry=sha(old/"analysis-lock.json"), generator=spec, panels=panels,
                   reserve=reserve, epoch=epoch, reverse=secrets.randbits(1), image=sha(path/"image.json"))
        reg["fixed"] = digest(reg)
        dump(path/"registration.json",reg)
        dump(path/"history.json",dict(fixed=reg["fixed"],snapshots=[origin,current],draws={},stages=[],
                                      reviews=[],ended=False,placements={},attempts={},finished={},errors={}))
        require(not root.exists(), "existing study")
        path.rename(root)
        ledger = r.PRIVATE/".research-exposures.json"
        entries = read(ledger) if ledger.exists() else {}
        entries[root.name+":final"] = dict(heldout=[gen.token("family",s) for s in reserve],
                                          development=[],fresh=True)
        dump(ledger,entries)


def load(root):
    reg,h = read(root/"registration.json"),read(root/"history.json")
    cfg = controller()
    require(h["fixed"] == reg["fixed"] == digest({k:v for k,v in reg.items() if k!="fixed"})
            and reg["fleet"]==f.settings() and reg["pin"]==r.pinned(cfg)
            and reg["image"]==sha(root/"image.json") and reg["actual"]==read(root/"verified-image.json")
            and h["snapshots"][:2]==[reg["start"],reg["inherited"]], "changed fleet study")
    for snap in h["snapshots"]:
        r.trees.verify(root/"store",snap,reg["base"],reg["plan"]["workspace"])
    require(len(h["reviews"])<=1, "unexpected outer review")
    if h["reviews"]:
        v, = h["reviews"]
        require(v["parent"]==reg["inherited"] and not v["human_solution"]
                and v["snapshot"]==h["snapshots"][-1]!=reg["start"], "unpaired review")
    gen.restore(root,reg,h,[stage(reg,"development"),stage(reg,"heldout")])
    return reg,h,cfg


def stage(reg, split):
    panel, = reg["panels"]["rounds"]
    return dict(order=panel["development" if split=="development" else "evaluation"],
                split=split,role="inner")


def draw(root,reg,h,cfg,split):
    require(split=="development" or len(h["reviews"])==1, "review before drawing pairs")
    with r.slots.batch_lock(r.PRIVATE/"research-exposures","register"):
        gen.ensure(root,reg,h,stage(reg,split),cfg)
    group = reg["index"][split]
    require(len({v["family"] for v in group.values()})==len(group)==len(stage(reg,split)["order"])
            and all(row["family"] not in reg["reserve"] for row in group.values()), "invalid draw")


def packet(root,reg,h,name,host,slot,arm,order,minimum):
    outer = arm == "outer"
    split = "development" if arm in ("outer","development") else "heldout"
    snap = dict(origin=reg["start"],current=h["snapshots"][-1],
                development=reg["inherited"],outer=reg["inherited"])[arm]
    part = gen.location(root,stage(reg,split))
    spec = dict(snapshot=snap,system=reg["plan"]["system"],base=reg["base"],policy=reg["plan"]["workspace"],
                fixed=reg["fixed"],repeat=0,split=split,line=reg["fleet"]["line"],arm=arm,
                store=str(root/"jobs"/name/"store"),draw_sha256=h["draws"][part.name])
    job = dict(host=host,slot=slot,order=order,name=name,research=spec,role="outer" if outer else "inner",
               fleet=reg["fleet"],pin=reg["pin"],epoch=reg["epoch"],minimum=minimum)
    return job,part


def stage_packet(root,reg,job,part):
    work = root/"jobs"/job["name"]
    if work.exists():
        require(read(work/"packet/job.json")==job, "existing assignment changed")
        return work
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        base = Path(tmp)/"new"
        packet = base/"packet"
        dst = packet/"input"
        (dst/"inputs/cases").mkdir(parents=True)
        (dst/"truth").mkdir()
        snap = job["research"]["snapshot"]
        shutil.copytree(root/"store"/snap, base/"store"/snap)
        shutil.copyfile(root/"image.json",packet/"image.json")
        order = job["order"]
        lines = {v["id"]:v for v in map(r.json.loads,(part/"inputs/cases.jsonl").read_text().splitlines())}
        refs = read(part/"references.json")
        with (dst/"inputs/cases.jsonl").open("w") as stream:
            for key in order:
                shutil.copytree(part/"inputs/cases"/key,dst/"inputs/cases"/key)
                shutil.copyfile(part/"truth"/(key+".truth"),dst/"truth"/(key+".truth"))
                print(r.json.dumps(lines[key]),file=stream)
        refs["references"] = {key:refs["references"][key] for key in order}
        dump(dst/"references.json",refs)
        dump(packet/"job.json",job)
        work.parent.mkdir(exist_ok=True)
        base.rename(work)
    return work
