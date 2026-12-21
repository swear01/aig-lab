"""Admission checks in disposable containers, before any Codex or quota requests."""

import json
from pathlib import Path
import tempfile
import time

from bench import run
from harness import driver, research_snapshot as snapshots, slots
from harness.common import ROOT


_READBACK = """
import hashlib, os, sys
from pathlib import Path
assert os.getuid() != 0 and Path.cwd() == Path('/work')
phase = sys.argv[1]
assert not any(Path(p).exists() for p in sys.argv[2:])
assert not any(Path(p).exists() for p in ('/.codex', '/AGENTS.md', '/var/run/docker.sock', '/work/heldout'))
assert not list(Path('/task').iterdir())
assert Path('/work/development').exists() == (phase == 'outer')
if phase != 'registered':
    files = {p: Path(p).read_text() for p in Path('/work/INDEX.txt').read_text().splitlines() if Path(p).is_file()}
    assert files['/work/environment/AGENTS.md'] == 'workspace only'
    assert files['/work/environment/Skills/probe/SKILL.md'] == 'document'
    if phase == 'outer':
        assert files['/work/development/record'] == 'development only'
print(hashlib.sha256(Path('/opt/eda/README.txt').read_bytes()).hexdigest())
"""


def _isolation(info, resources):
    config = info["HostConfig"]
    mounts = [(m["Type"], m["Source"], m["Destination"], m["RW"]) for m in info["Mounts"]
              if m["Type"] != "tmpfs" or m["Destination"] not in config["Tmpfs"]]
    if (config["NetworkMode"] != "none" or not config["ReadonlyRootfs"]
            or set(config["Tmpfs"]) != {"/task", "/tmp", "/work"}
            or mounts != [("bind", str(resources), "/opt/eda/README.txt", False)]):
        raise ValueError("unexpected research mounts or network access")


def check(root, batch, profile):
    """Verify file discovery, round-trip and reset under the actual slot limits."""
    from harness.research_runtime import neutralize

    research = batch["research"]
    base, policy = research["base"], research["policy"]
    image = batch["identity"]["daemon_id"]
    cpuset, = batch["cpusets"]
    registered = (Path(research["store"]), research["snapshot"])
    with slots.reserve(profile, cpuset), tempfile.TemporaryDirectory(dir=root) as tmp:
        host = Path(tmp)
        canary = host / "AGENTS.md"
        sealed = host / "heldout"
        canary.write_text("host only")
        sealed.mkdir()
        (sealed / "score").write_text("sealed")
        source = host / "fixture"
        skill = source / "Skills" / "probe"
        skill.mkdir(parents=True)
        (source / "AGENTS.md").write_text("workspace only")
        (skill / "SKILL.md").write_text("document")
        development = host / "development"
        development.mkdir()
        (development / "record").write_text("development only")
        store = host / "store"
        fixture = (store, snapshots.freeze(source, store, base, policy))

        # The first workspace leaves both a marker and development records behind.
        for phase, tree, records in (("outer", fixture, development), ("inner", fixture, None),
                                     ("registered", registered, None)):
            out = host / phase
            out.mkdir()
            report = {"versions": {}}
            docker, limits = run.local_docker(out, report, image, ROOT / batch["resources"], cpuset)
            if report["versions"]["image_id"] != image or report["resources"]["profile"] != profile:
                raise ValueError("probe image or profile mismatch")
            neutralize(out, limits)
            resources = out / "resources.txt"
            deadline = time.monotonic() + batch["preflight_seconds"]
            with run.container(docker, image, deadline, driver.IDLE, limits) as name:
                run.checked([*docker, "start", name], run.remaining(deadline))
                info, = json.loads(run.checked([*docker, "inspect", name], run.remaining(deadline)).stdout)
                _isolation(info, resources)
                slots.measure(docker, name, deadline, profile, cpuset)
                snapshots.probe(docker, name, deadline, *tree, base, policy, records)
                check_files = [*docker, "exec", name, "python3", "-I", "-B", "-c", _READBACK,
                               phase, str(canary), str(sealed), str(ROOT)]
                observed = run.checked(check_files, run.remaining(deadline)).stdout.decode().strip()
                if observed != run.digest(resources.read_bytes()):
                    raise ValueError("incorrect resource entry point")
                if phase == "outer":
                    from harness.research_outer import _quiesce
                    _quiesce(docker, name, deadline)
                snapshots.capture(docker, name, deadline, out / "copy", policy)
                if snapshots.freeze(out / "copy", store, base, policy) != tree[1]:
                    raise ValueError("snapshot rebuild mismatch")
        snapshots.verify(*registered, base, policy)
    return dict(snapshot=registered[1], fixed=research["fixed"], resources_sha256=observed,
                discovery=True, isolation=True, reset=True, rebuild=True)
