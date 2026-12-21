"""Use the first real run per model as the host's infrastructure check."""

from pathlib import Path

from bench import run
from harness import audit
from harness.common import assignments, dump, label, read


def index(root, host):
    return root.parent / f".last-smoke-{host}.json"


def plan(root, batch):
    source = batch["source"]
    identity = dict(host=batch["host"], commit=batch["harness_commit"], image=batch["identity"],
                    config=source[batch["config"]], resources=source[batch["resources"]],
                    billing=source["configs/billing.json"],
                    effective={k: v["effective"] for k, v in batch["billing"].items()})
    if "research" in batch:
        identity["research"] = {k: batch["research"][k] for k in ("fixed", "snapshot", "split")}
    if not batch["order"]:
        raise ValueError("no cases assigned to this host")
    first = {}
    for name, (alias, _) in assignments(batch).items():
        first.setdefault(alias, name)
    if not first:
        raise ValueError("no remaining runs on this host")
    identity["effective"] = {k: identity["effective"][k] for k in first}
    try:
        last = read(index(root, identity["host"]))
        prior = last["batch"]
        if not isinstance(prior, str) or not prior or Path(prior).name != prior or prior == ".." or prior == root.name:
            raise ValueError("invalid smoke source")
        folder = root.parent / prior
        audit.verify_hash(folder, "batch.json", last["batch_sha256"])
        previous = read(folder / "batch.json")["smoke"]
        if previous == dict(identity=identity, first=first, covered_by=None):
            audit.check(last["effective"] == identity["effective"], "billing changed during first wave")
            audit.check(read(folder / "smoke-passed.json") == last, "invalid smoke proof")
            for name in first.values():
                audit.verify_hash(folder, f"{name}/run.json", last["runs"][name])
                audit.check(not (folder / name / "infra_error").exists(), "invalidated smoke")
            return dict(identity=identity, first={}, covered_by=last)
    except (OSError, KeyError, TypeError, ValueError):
        pass  # Missing or damaged evidence requires a fresh first wave.
    return dict(identity=identity, first=first, covered_by=None)


def check_run(root, batch, alias):
    folder = root / batch["smoke"]["first"][alias]
    record = read(folder / "run.json")
    audit.check_infrastructure(folder, batch, record, alias)
    audit.check(label(batch, alias, record["case_name"]) == folder.name, "wrong first case")
    return record["billing"]["effective"]


def publish(root, batch, effective):
    first = batch["smoke"]["first"]
    proof = dict(batch=root.name, batch_sha256=run.digest((root / "batch.json").read_bytes()),
                 runs={name: run.digest((root / name / "run.json").read_bytes()) for name in first.values()},
                 effective=effective)
    dump(root / "smoke-passed.json", proof)
    dump(index(root, batch["host"]), proof)
