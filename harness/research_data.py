"""Private Astra partitions and the allowlisted development view for the outer loop."""

import json
from pathlib import Path
import re
import tempfile

from bench import run
from bench.verify import truth_rows
from harness.common import assignments, dump, read


_SENSITIVE = re.compile(
    r"(?i)/home/|/root/|/var/tmp/|\.truth\b|\bsk-[\w-]+|authorization:|private key"
    r"|(?:api[_-]?key|access[_-]?token|password)\s*[\"']?\s*[:=]")


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _file(path):
    run.require_file(path)
    _check(path.resolve() == path.absolute(), "indirect research input")
    return path


def _case(source, key, depth):
    directory = source / "inputs" / "cases" / key
    public = {name: run.read_file(_file(directory / name), run.MAX_SOURCE) for name in run.PUBLIC_FILES}
    _check(not any(_SENSITIVE.search(body.decode()) for body in public.values()), "private marker in public task")
    spec = json.loads(public["case.json"])
    truth = run.read_file(_file(source / "truth" / (key + ".truth")), run.MAX_TRUTH)
    rows = truth_rows(truth, *run.dimensions(spec))
    _check(spec["depth"] == depth, "unregistered depth")
    record = dict(id=key, case=spec, input_count=1 << spec["inputs"],
                  artifacts={f"task/{k}": run.digest(v) for k, v in public.items()},
                  truth_sha256=run.digest(truth), normalized_truth_sha256=run.digest(b"\n".join(rows)))
    return record, public, truth


def validate_exposure(history):
    for field, pattern in (("cases", r"[a-zA-Z0-9_]+"), ("families", r"[a-zA-Z0-9_.:-]+"), ("truths", r"[a-f0-9]{64}")):
        _check(isinstance(history[field], list) and all(re.fullmatch(pattern, s) for s in history[field]),
               "invalid prior exposure list")


def _validate(source, selection, depth):
    _check(type(depth) is int and isinstance(selection["sampling"], str) and selection["sampling"].strip(),
           "missing sampling plan or depth")
    history = selection["exposure"]
    validate_exposure(history)
    seen, truths, families = set(), set(), {}
    previous = {k: {v.casefold() for v in history[k]} for k in ("cases", "families", "truths")}
    for case in selection["cases"]:
        key, family, split, ref = (case[k] for k in ("id", "family", "split", "reference"))
        _check(re.fullmatch(r"[a-zA-Z0-9_]+", key) and key.casefold() not in seen, "unsafe or duplicate case")
        _check(split in ("development", "heldout") and type(ref) is int and ref >= 0,
               "invalid split or reference")
        _check(re.fullmatch(r"[a-zA-Z0-9_.:-]+", family)
               and families.setdefault(family.casefold(), (family, split)) == (family, split),
               "invalid or overlapping family")
        record, public, truth = _case(source, key, depth)
        normal = record["normalized_truth_sha256"]
        _check(normal not in truths, "duplicate normalized truth")
        seen.add(key.casefold())
        truths.add(normal)
        known = key.casefold() in previous["cases"] or normal in previous["truths"]
        related = family.casefold() in previous["families"]
        _check(split != "heldout" or not (known or related), "prior exposure in heldout")
        yield case, record, public, truth, "known" if known else "same_family" if related else split
    _check({split for _, split in families.values()} == {"development", "heldout"}, "empty partition")


def build_manifest(source: Path, selection: dict, depth: int) -> dict:
    """Bind reviewed public tasks and truths beside the private selection to their exact bytes."""
    cases = [dict(case, truth_sha256=record["truth_sha256"], artifacts=record["artifacts"])
             for case, record, *_ in _validate(source, selection, depth)]
    return dict(selection, cases=cases)


def prepare(root: Path, manifest: Path, depth: int) -> dict:
    """Materialize only the approved files in separate preflight-compatible directories."""
    raw = _file(manifest).read_bytes()
    selection = json.loads(raw)
    index = {"development": {}, "heldout": {}}
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check(root.absolute() == root.resolve() and all(not (root / s).exists() for s in index),
           "partition already exists or indirect path")
    with tempfile.TemporaryDirectory(dir=root) as staging:
        stage = Path(staging)
        for split in index:
            (stage / split / "truth").mkdir(parents=True)
        for case, record, public, truth, status in _validate(manifest.parent, selection, depth):
            _check(all(case[k] == record[k] for k in ("truth_sha256", "artifacts")), "reviewed input changed")
            key, split = case["id"], case["split"]
            dest = stage / split
            folder = dest / "inputs" / "cases" / key
            folder.mkdir(parents=True)
            for name, data in public.items():
                (folder / name).write_bytes(data)
            (dest / "truth" / (key + ".truth")).write_bytes(truth)
            with (dest / "inputs/cases.jsonl").open("a") as stream:
                print(json.dumps(record), file=stream)
            index[split][key] = dict(family=case["family"], reference=case["reference"], exposure=status,
                                     truth=record["truth_sha256"], normalized=record["normalized_truth_sha256"])
        for split, group in index.items():
            refs = {k: {str(depth): rec["reference"]} for k, rec in group.items()}
            dump(stage / split / "references.json", dict(references=refs, rule="registered R at target depth",
                                                         source=dict(manifest_sha256=run.digest(raw))))
            (stage / split).rename(root / split)
    return index


def _tokens(records):
    return sorted({run.digest(f"{kind}:{value.casefold()}".encode()) for key, row in records.items()
                   for kind, value in (("case", key), ("family", row["family"]), ("truth", row["normalized"]))})


def reserve(registry: Path, study: str, heldout: dict, development: dict | None = None, *,
            fresh=False, generated=False):
    """Under the host lock, bar all previous exposures from future unseen comparisons."""
    _check(study and (heldout or (generated and development)) and not registry.is_symlink(), "invalid reservation")
    entries = read(_file(registry)) if registry.exists() else {}
    unseen = _tokens(heldout)
    known = _tokens(development or {})
    _check(set(unseen).isdisjoint(known), "overlapping partitions")
    reservation = dict(heldout=unseen, development=known)
    if fresh:
        _check(development or (generated and heldout), "missing stream development partition")
        reservation["fresh"] = True
        identities = {run.digest(f"{kind}:{value.casefold()}".encode())
                      for key, row in (development or {}).items()
                      for kind, value in (("case", key), ("truth", row["normalized"]))}
    if study in entries:
        _check(entries[study] == reservation, "changed reservation")
        return
    for prior in entries.values():
        if fresh:
            _check(identities.isdisjoint(prior["development"]) and set(known).isdisjoint(prior["heldout"]),
                   "previously reserved stream data")
        if prior.get("fresh"):
            _check(set(known).isdisjoint(prior["heldout"]), "reserved stream holdout")
        _check(set(unseen).isdisjoint(prior["heldout"] + prior["development"]),
               "previously reserved holdout")
    entries[study] = reservation
    with tempfile.NamedTemporaryFile(dir=registry.parent, mode="w", delete=False) as stream:
        json.dump(entries, stream)
    Path(stream.name).replace(registry)


def _program(folder, event):
    if "solver.py" not in event["artifacts"]:
        return None
    _check(re.fullmatch(r"call-[\w-]+", event["id"]), "unsafe call id")
    data = run.read_file(_file(folder / event["id"] / "solver.py"), run.MAX_SOURCE)
    _check(run.digest(data) == event["artifacts"]["solver.py"], "changed call source")
    text = data.decode()
    if _SENSITIVE.search(text):
        return None
    return text


def _evidence(folder, record):
    """Do not forward execution diagnostics, environment variables, or raw archives."""
    for e in record["calls"]:
        verdict = e.get("verdict") or {}
        metrics = {k: verdict[k] for k in ("equivalent", "ands", "depth", "counterexample")
                   if type(verdict.get(k)) in (bool, int)}
        _check(e["tool"] in {"run_python", "submit", "delegate"} and re.fullmatch("[a-z_]+", e["status"]),
               "invalid tool record")
        yield dict(tool=e["tool"], status=e["status"], elapsed=e["end"] - record["start"],
                   verdict=metrics, program=_program(folder, e))


def handoff(destination: Path, batches: list[Path]) -> dict:
    """Only audited development artifacts cross this boundary. The returned index stays on the host."""
    _check(batches and len(set(batches)) == len(batches), "missing or duplicate development batch")
    exposed = {}
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        stage = Path(staging)
        for source in batches:
            raw = _file(source / "batch.json").read_bytes()
            batch = json.loads(raw)
            _check(batch["research"]["split"] == "development", "not a development batch")
            cases = _file(source / "cases.jsonl").read_bytes()
            _check(run.digest(cases) == batch["cases_sha256"], "changed cases")
            tasks = {x["id"]: x for x in map(json.loads, cases.splitlines())}
            rows = read(_file(source / "usage.json"))
            expected = assignments(batch)
            _check(rows and len(rows) == len(expected) and {r["label"] for r in rows} == expected.keys()
                   and all(r["state"] == "verified" for r in rows), "incomplete development audit")
            for row in rows:
                label = row["label"]
                _check(re.fullmatch(r"[\w.-]+", label) and label not in {".", ".."}, "unsafe label")
                key = expected[label][1]
                folder = source / label
                data = _file(folder / "run.json").read_bytes()
                record = json.loads(data)
                _check(row["case"] == record["case_name"] == key and record["batch_sha256"] == run.digest(raw)
                       and record["truth_sha256"] == tasks[key]["truth_sha256"]
                       and record["stop_class"] in ("auto", "timeout") and not record["infrastructure_errors"]
                       and not (folder / "infra_error").exists(), "wrong development run")
                name = f"example-{len(exposed)}"
                target = stage / name
                target.mkdir()
                for file in run.PUBLIC_FILES:
                    body = run.read_file(_file(folder / "task" / file), run.MAX_SOURCE)
                    _check(run.digest(body) == tasks[key]["artifacts"][f"task/{file}"], "changed public file")
                    (target / file).write_bytes(body)
                dump(target / "events.json", dict(stop=record["stop_class"], calls=list(_evidence(folder, record))))
                exposed[name] = dict(case=key, batch_sha256=run.digest(raw), run_sha256=run.digest(data),
                                     files={p.name: run.digest(p.read_bytes()) for p in sorted(target.iterdir())})
        _check(not destination.exists() and destination.absolute() == destination.resolve(), "unsafe development view")
        stage.rename(destination)
    return exposed
