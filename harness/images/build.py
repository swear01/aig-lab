"""Build the solver Dockerfile and record the inputs and local image identity."""

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile

from bench import run
from harness.common import dump, read
from harness.identity import config_digest

HERE = Path(__file__).resolve().parent


def archive_identity(archive):
    """Return (manifest digest, config digest, layers) of a one-image OCI archive."""
    with tarfile.open(archive) as tar:
        def blob(digest):
            return json.load(tar.extractfile("blobs/" + digest.replace(":", "/")))

        entry, = json.load(tar.extractfile("index.json"))["manifests"]
        config = blob(entry["digest"])["config"]["digest"]
        return entry["digest"], config, blob(config)["rootfs"]["diff_ids"]


def add_docker_manifest(archive):
    """Add manifest.json so the classic image store can load the OCI archive too."""
    with tarfile.open(archive) as tar:
        def document(name):
            return json.load(tar.extractfile(name))

        def path(digest):
            return "blobs/" + digest.replace(":", "/")

        entry, = document("index.json")["manifests"]
        image = document(path(entry["digest"]))
    data = json.dumps([dict(Config=path(image["config"]["digest"]), RepoTags=None,
                            Layers=[path(layer["digest"]) for layer in image["layers"]])]).encode()
    info = tarfile.TarInfo("manifest.json")
    info.size, info.mode = len(data), 0o644
    with tarfile.open(archive, "a") as tar:
        tar.addfile(info, io.BytesIO(data))


def build(out, jobs, builder=None):
    if jobs <= 0 or Path("/var/tmp/aig-lab").resolve() not in out.resolve().parents:
        raise ValueError("use a positive job count and a new output under /var/tmp/aig-lab/")
    out.mkdir(mode=0o700, parents=True)
    endpoint = run.docker_endpoint()
    docker = ["docker", "--config", str(out / ".docker"), "--host", endpoint]
    metadata = out / "metadata.json"
    archive = out / "image.tar"
    # A named builder (for example one limited to some CPUs) writes an archive and leaves the image store alone.
    action = ["build"] if builder is None else [
        "buildx", "build", "--builder", builder, "--provenance=false", "--output", f"type=oci,dest={archive}"]
    command = [*docker, *action, "--target", "solver", "--build-arg", f"JOBS={jobs}",
               "--metadata-file", str(metadata), "--progress=plain", str(HERE)]
    files = ["Dockerfile", ".dockerignore", "rebuild", "README.txt", "lsils-cxx", "example.cpp", "binding.cpp", "aigtools.py", "taskaig.py", "aigsearch.py", "aigwords.py",
             *sorted(f"aigblocks/{path.name}" for path in (HERE / "aigblocks").glob("*.py"))]
    record = dict(command=command, source={f: run.digest((HERE / f).read_bytes()) for f in files},
                  plan=["docs/proposal.md#實驗", "docs/protocol.md#環境與模型",
                        "docs/environment.md#修改權限", "docs/environment.md#執行與驗收"])
    dump(out / "run.json", record)
    if builder is not None:
        # The builder is defined in the operator's buildx state, not in the empty config directory.
        state = os.environ.get("BUILDX_CONFIG") or os.path.join(
            os.environ.get("DOCKER_CONFIG") or os.path.expanduser("~/.docker"), "buildx")
        subprocess.run(command, check=True, env=dict(os.environ, BUILDX_CONFIG=state))
        manifest, digest, layers = archive_identity(archive)
        add_docker_manifest(archive)
        identity = dict(config_digest=digest, layers=layers, daemon_ids=[manifest, digest])
        record.update(archive=str(archive), image=identity, metadata_sha256=run.digest(metadata.read_bytes()))
        dump(out / "manifest.json", record)
        dump(out / "run.json", record)
        print(json.dumps(identity, indent=2))
        return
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
    parser.add_argument("--builder", help="buildx builder; writes image.tar instead of loading the image")
    args = parser.parse_args()
    os.umask(0o077)
    build(args.out.resolve(), args.jobs, args.builder)
