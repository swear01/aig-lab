"""Assemble a new image from a reviewed local base without starting a container."""

import argparse
import json
from pathlib import Path
import re
import subprocess

from bench import run


def parser(description):
    cli = argparse.ArgumentParser(description=description)
    cli.add_argument("--base", required=True, help="full local Docker sha256 image ID")
    cli.add_argument("--out", type=Path, required=True,
                     help="new build directory under /var/tmp/aig-lab/<batch>/")
    return cli


def inventory(layer):
    files = {}
    for path in sorted(layer.rglob("*")):
        if path.is_symlink() or path.is_dir():
            continue
        data = path.read_bytes()
        name = path.relative_to(layer).as_posix()
        if any(marker in data for marker in (b"/home/", b"/Users/", b"/root/", b"/var/tmp/")):
            raise ValueError(f"private build path in {name}")
        files[name] = run.digest(data)
    return files


def install(docker, base, layer):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", base) or run.image_id(docker, base) != base:
        raise ValueError("expected the exact local base image ID")
    cid = subprocess.check_output([*docker, "create", "--pull=never", "--network=none", base],
                                  text=True).strip()
    try:
        subprocess.run([*docker, "cp", str(layer) + "/.", cid + ":/"], check=True)
        image = subprocess.check_output([*docker, "commit", cid], text=True).strip()
    finally:
        subprocess.run([*docker, "rm", cid], check=True, stdout=subprocess.DEVNULL)
    return run.image_id(docker, image)


def build(args, stage):
    out = args.out.resolve()
    if Path("/var/tmp/aig-lab") not in out.parents:
        raise ValueError("keep build artifacts under /var/tmp/aig-lab/<batch>/")
    out.mkdir(mode=0o700, parents=True)
    layer = out / "layer"
    layer.mkdir()
    metadata = stage(args, layer)
    layer.chmod(0o755)
    for folder in layer.rglob("*"):
        if not folder.is_symlink() and folder.is_dir():
            folder.chmod(0o755)
    endpoint = run.docker_endpoint()
    record = {"arguments": vars(args), "docker_endpoint": endpoint,
              "plan": ["docs/proposal.md#實驗", "docs/protocol.md#環境與模型",
                       "docs/environment.md#執行與驗收"]}
    manifest = {"base": args.base, "sha256": inventory(layer), **metadata}
    docker = ["docker", "--config", str(out / ".docker"), "--host", endpoint]
    manifest["id"] = install(docker, args.base, layer)
    (out / "image-id").write_text(manifest["id"] + "\n")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (out / "run.json").write_text(json.dumps({**record, **manifest}, default=str, indent=2) + "\n")
    print(manifest["id"])
