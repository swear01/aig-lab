"""Build the solver Dockerfile and record the inputs and local image identity."""

import argparse
import json
import os
from pathlib import Path
import subprocess

from bench import run
from harness.common import dump, read
from harness.identity import config_digest

HERE = Path(__file__).resolve().parent


def build(out, jobs):
    if jobs <= 0 or Path("/var/tmp/aig-lab").resolve() not in out.resolve().parents:
        raise ValueError("use a positive job count and a new output under /var/tmp/aig-lab/")
    out.mkdir(mode=0o700, parents=True)
    endpoint = run.docker_endpoint()
    docker = ["docker", "--config", str(out / ".docker"), "--host", endpoint]
    metadata = out / "metadata.json"
    command = [*docker, "build", "--target", "solver", "--build-arg", f"JOBS={jobs}",
               "--metadata-file", str(metadata), "--progress=plain", str(HERE)]
    files = ["Dockerfile", ".dockerignore", "rebuild", "README.txt", "lsils-cxx", "example.cpp", "binding.cpp", "abc-rc.patch", "aig-cli.patch", "aigtools.py", "taskaig.py"]
    record = dict(command=command, source={f: run.digest((HERE / f).read_bytes()) for f in files},
                  plan=["docs/proposal.md#實驗", "docs/protocol.md#環境與模型",
                        "docs/environment.md#修改權限", "docs/environment.md#執行與驗收"])
    dump(out / "run.json", record)
    subprocess.run(command, check=True)
    result = read(metadata)
    digest = result.get("containerimage.config.digest")
    manifest = result["containerimage.digest"]
    # The classic store names the local image by config, the containerd store by manifest.
    for ref in dict.fromkeys((manifest, digest)):
        if not ref:
            continue
        info = subprocess.run([*docker, "image", "inspect", ref], capture_output=True)
        if info.returncode == 0:
            image, = json.loads(info.stdout)
            break
    else:
        raise RuntimeError("built image is not present in the selected local Docker store")
    if image["Id"] not in (manifest, digest):
        raise ValueError("unexpected image ID")
    layers = image["RootFS"]["Layers"]
    if not digest:
        digest = config_digest(docker, image["Id"], layers)
    identity = dict(config_digest=digest, layers=layers,
                    daemon_ids=list(dict.fromkeys((manifest, digest))))
    record.update(id=image["Id"], image=identity, metadata_sha256=run.digest(metadata.read_bytes()))
    dump(out / "manifest.json", record)
    dump(out / "run.json", record)
    print(json.dumps(identity, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, required=True, help="parallel jobs per build stage")
    args = parser.parse_args()
    os.umask(0o077)
    build(args.out.resolve(), args.jobs)
