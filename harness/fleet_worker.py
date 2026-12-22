"""One local, single-slot executable for a preassigned, private packet."""
import argparse
import os
from pathlib import Path
import sys
import time

from harness import research as r, fleet_policy as f, slots, audit, preflight, smoke, codex_quota
from harness.common import read, dump, ROOT
from harness.research import require, sha
from harness.research_runtime import REFERENCES, digest, environment


def prepare(folder, packet, cfg, profile):
    job = read(packet/"job.json")
    part = packet/"input"
    args = argparse.Namespace(inputs=part/"inputs", truth_dir=part/"truth", config=r.BATCH,
                              out=folder, references=part/"references.json", manifest=packet/"image.json")
    spec = job["research"]
    role = job["role"]
    cfg = dict(cfg, research=spec, role=role)
    if role == "outer":
        cfg.update(duration=read(f.CONFIG/"plan.json")["outer_seconds"])
        cfg.update(environment=environment(role, cfg["duration"], cfg["children"]))
    folder.mkdir()
    batch, records = preflight.freeze(args, cfg, folder, fleet_cache=folder.parents[2]/"verified-image.json")
    require(batch["billing"]["astra"]["effective"] == "subscription", "wrong account type")
    batch.update(fleet_epoch=job["epoch"],fleet_minimum=job["minimum"],mode=spec["split"], fleet=job["fleet"], references=REFERENCES+[
        "docs/protocol.md#多機首輪", "docs/environment.md#多機派題", "docs/families.md#astra-自動題流"])
    if role == "inner":
        batch["smoke"] = smoke.plan(folder, batch)
    dump(folder/"batch.json", batch)
    checks = preflight.check_image(folder, batch, records, profile)
    checks["workspace"] = r.research_probe.check(folder, batch, profile)
    checks["batch"] = sha(folder/"batch.json")
    dump(folder/"checks.json", checks)


def verify(folder, job, cfg, profile):
    batch = read(folder/"batch.json")
    checks = read(folder/"checks.json")
    pin = r.pinned(cfg)
    require(batch["harness_commit"] == pin["revision"] == job["pin"]["revision"]
            and batch["source"] == pin["source"] == job["pin"]["source"]
            and batch["clients"]["codex"] == job["pin"]["codex"] == pin["codex"]
            and pin["python"] == job["pin"]["python"] and batch["host"] == cfg["host"]
            and batch["cpusets"] == cfg["cpusets"] and batch["order"] == cfg["order"]
            and batch["models"] == cfg["models"] and batch["subscription_stop_percent"] == cfg["subscription_stop_percent"]
            and batch["fleet_epoch"]==job["epoch"] and batch["fleet_minimum"]==job["minimum"]
            and batch["research"] == job["research"] and batch["fleet"] == job["fleet"]
            and batch["role"] == job["role"] and batch["billing"]["astra"]["effective"] == "subscription"
            and batch["cases_sha256"] == sha(folder/"cases.jsonl")
            and batch["identity"]["config_digest"] == job["research"]["base"]
            and batch["identity"]["layers"] == cfg["image"]["layers"]
            and checks["workspace"]["snapshot"] == job["research"]["snapshot"]
            and checks["batch"] == sha(folder/"batch.json"), "worker proof mismatch")
    return batch


def work(packet, action, signature, reserved=None):
    require(sha(packet/"job.json") == signature, "packet changed")
    job = read(packet/"job.json")
    spec = job["research"]
    folder = packet.parent/job["name"]
    host, slot = job["host"], job["slot"]
    cfg, profile = f.session(packet.parent, host, slot, job["order"])
    require(os.sched_getaffinity(0) == slots._cores(slot), "invalid worker affinity")
    if action!="inspect" and not f.available(host,[slot]):
        return os.EX_TEMPFAIL
    require(job["fleet"] == f.settings() and spec["system"] == read(f.CONFIG/"plan.json")["system"]
            and spec["store"] == str(packet.parent/"store"), "changed packet policy")
    r.trees.verify(Path(spec["store"]), spec["snapshot"], spec["base"], spec["policy"])
    with slots.batch_lock(folder, "dispatch"):
        if not (folder/"checks.json").exists():
            require(action == "prepare", "missing preflight")
            if folder.exists():
                require(not (folder/"progress.json").exists() and not (folder/"run").exists()
                        and not (folder/"codex-quota.jsonl").exists(), "cannot replace spent preflight")
                folder.rename(folder.with_name(folder.name+f"-partial-{time.time_ns()}"))
            prepare(folder, packet, cfg, profile)
        batch = verify(folder, job, cfg, profile)
        if action == "inspect":
            with slots.batch_lock(folder,"workers"), slots.reserve(profile,slot):
                label, = r.assignments(batch)
                out = folder/label
                if (folder/"usage.json").exists():
                    print("complete")
                elif (out/"run.json").exists():
                    rec = read(out/"run.json")
                    require(rec["stop_class"]=="infrastructure_error" and rec["infrastructure_errors"],
                            "recover completed archive before retry")
                    print("infrastructure")
                else:
                    require(not out.exists() and not (folder/"progress.json").exists(), "unknown live state")
                    print("unspent")
            return
        if action == "prepare":
            return
        require(job["role"] == "inner", "outer runs only on controller")
        if (folder/"usage.json").exists():
            require(audit.audit(folder, packet/"input/truth")==read(folder/"usage.json"), "changed session")
            return
        progress=folder/"progress.json"
        if progress.exists():
            state=read(progress)
            require(state.get("awaiting_quota_review") and not state["active"] and not state["done"]
                    and not any(folder.glob("*/run.json")), "spent attempt requires explicit review")
        require(reserved is not None and reserved>=job["minimum"], "missing global reservation")
        if not f.guard(folder,job["epoch"],reserved):
            return os.EX_TEMPFAIL
        result = r.dispatcher.dispatch(folder, batch, packet/"input/truth", {})
        if result == "quota_review":
            state=read(folder/"progress.json")
            require(not state["done"] and not state["active"] and not any(folder.glob("*/run.json")),
                    "quota refusal after model use")
            return os.EX_TEMPFAIL
        codex_quota.record(folder,batch,outstanding=0)
        rows = audit.audit(folder, packet/"input/truth")
        require(len(rows)==1 and audit.export(folder, rows)==0, "worker audit failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("packet",type=Path)
    parser.add_argument("action",choices=("prepare","work","inspect"))
    parser.add_argument("signature")
    parser.add_argument("--reserved",type=int)
    args = parser.parse_args()
    os.umask(0o077)
    sys.exit(work(args.packet,args.action,args.signature,args.reserved))
