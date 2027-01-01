"""The files that a Freehand task gets: the function, and the search program without anything about its evaluation."""

import base64
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile

from harness import relay_shallow
from harness.baseline import settings as profile

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("bench/__init__.py", "bench/verify.py", "harness/__init__.py", "harness/baseline_guest.py",
           "harness/function_aig.py", "harness/affine.py", "harness/symmetry.py", "harness/partition.py",
           "harness/flat.py", "harness/overlay.py",
           "harness/relay_guest.py", "harness/relay_joint.py", "harness/relay_logic.py",
           "harness/relay_escape.py", "harness/relay_abc.py", "harness/relay_native.py", "harness/relay_native.cpp",
           "harness/relay_aiger.h", "harness/relay_walk.h", "harness/images/aigtools.py", "harness/images/aigwords.py")
# Only for settings that use this engine; relay_shallow.py imports relay_engine.py.
SHALLOW = "harness/relay_shallow.py", "harness/relay_shallow.cpp", "harness/relay_engine.py"
# The batch that these settings come from, which the search itself does not read.
BATCH = {"purpose", "cases", "seeds", "profiles", "cpu", "short", "long", "native_flags", "cpu_seconds", "wall_seconds",
         "jobs", "source_seed", "templates"}
# Names of public benchmarks and of this project's records must not reach the model.
LEAK = re.compile(r"\bex\d+|iwls|issue|#\d\d|virtual.best|baseline/", re.I)


def files(settings, function):
    """{path: bytes} below /kit, and {program: compiler arguments} for its native parts."""
    cfg = json.loads((ROOT / settings).read_text())
    mode, = cfg["profiles"]
    short = profile(ROOT / cfg["short"])["flows"]
    search = {name: value for name, value in cfg.items() if name not in BATCH} | dict(
        mode=mode, jobs=cfg["jobs"], native_flags=cfg["native_flags"], short_flows=short,
        extra_flows=[flow for flow in profile(ROOT / cfg["long"])["flows"] if flow not in short])
    builds = {"native.so": [*cfg["native_flags"], "harness/relay_native.cpp"]}
    if "shallow" in cfg:
        if "engine" in cfg:
            raise ValueError("the kit does not build the engine of a cpu stage")
        relay_shallow.check(cfg)
        builds["shallow"] = [*cfg["shallow"]["flags"], "harness/relay_shallow.cpp"]
    found = {name: (ROOT / name).read_bytes() for name in SOURCES + (SHALLOW if "shallow" in cfg else ())}
    text = found["harness/function_aig.py"].decode()
    found["harness/function_aig.py"] = re.sub(r"data/baseline/ex\d+", "/task", text).replace("configs/baseline/", "/kit/").encode()
    found |= {"search.py": Path(__file__).with_name("search.py").read_bytes(),
              "search.json": (json.dumps(search, indent=1) + "\n").encode(), "function.json": (ROOT / function).read_bytes()}
    for name, data in found.items():
        if match := LEAK.search(data.decode()):
            raise ValueError(f"{name} would tell the model about {match.group()!r}")
    return found, builds


def case(folder):
    """The function and its format under neutral names."""
    found = json.loads((folder / "case.json").read_text())
    if found.keys() != {"inputs", "outputs", "depth"}:
        raise ValueError(f"{folder}: unexpected fields in case.json")
    text = (folder / "function.py").read_text()
    if match := LEAK.search(text):
        raise ValueError(f"{folder}: the function names {match.group()!r}")
    return found, {"case.json": json.dumps(found).encode(), "function.py": text.encode()}


def digests(found):
    return {name: hashlib.sha256(data).hexdigest() for name, data in sorted(found.items())}


def pack(folders):
    """A base64 archive of {directory: files}, for one command line."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:xz") as tar:
        for folder, found in folders.items():
            for name, data in sorted(found.items()):
                info = tarfile.TarInfo(f"{folder}/{name}")
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return base64.b64encode(raw.getvalue()).decode()
