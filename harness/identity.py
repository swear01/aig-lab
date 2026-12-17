"""Resolve a pinned Docker image across classic and containerd image stores."""

import hashlib
import json
import re
import subprocess
import tarfile


def validate_definition(definition):
    ids, layers = definition["daemon_ids"], definition["layers"]
    if not isinstance(ids, list) or not ids or not isinstance(layers, list) or not layers:
        raise ValueError("pin the Docker image IDs and ordered RootFS layers")
    for digest in [definition["config_digest"], *ids, *layers]:
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("expected a full sha256 digest")


def _check_archive(stream, digest, layers):
    """Read only the config and manifest from the stream. Do not unpack the image."""
    names = {"blobs/" + digest.replace(":", "/"), digest.split(":")[1] + ".json"}
    found = {}
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            if entry.name == "manifest.json" or entry.name in names:
                if not entry.isfile() or entry.name in found:
                    raise ValueError("invalid Docker image metadata")
                found[entry.name] = archive.extractfile(entry).read()
    manifest = json.loads(found.get("manifest.json", b"[]"))
    if len(manifest) != 1 or manifest[0]["Config"] not in names:
        raise ValueError("expected one image with the pinned config")
    config = found.get(manifest[0]["Config"])
    if not config or "sha256:" + hashlib.sha256(config).hexdigest() != digest:
        raise ValueError("image config digest mismatch")
    if json.loads(config)["rootfs"]["diff_ids"] != layers:
        raise ValueError("image config and inspected RootFS layers disagree")


def verify_image(docker, definition):
    """Return the local execution ID only after verifying its portable identity."""
    validate_definition(definition)
    digest = definition["config_digest"]
    for candidate in definition["daemon_ids"]:
        inspected = subprocess.run([*docker, "image", "inspect", "--", candidate], capture_output=True)
        if inspected.returncode:
            if b"No such image" in inspected.stderr:
                continue
            inspected.check_returncode()
        image, = json.loads(inspected.stdout)
        if image["Id"] != candidate or image["Config"].get("Volumes"):
            raise ValueError("unexpected local image ID or declared volumes")
        layers = image["RootFS"]["Layers"]
        if layers != definition["layers"]:
            raise ValueError("unexpected RootFS layer sequence")
        # Classic Docker names the image by config digest. A containerd store may
        # expose the OCI index or manifest digest instead.
        if candidate != digest:
            with subprocess.Popen([*docker, "image", "save", "--", candidate],
                                  stdout=subprocess.PIPE) as process:
                _check_archive(process.stdout, digest, layers)
                # Consume trailing tar padding before waiting for Docker to exit.
                while process.stdout.read(65536):
                    pass
                if process.wait():
                    raise RuntimeError("Docker image export failed")
        return dict(config_digest=digest, layers=layers, daemon_id=candidate)
    raise ValueError("none of the pinned image IDs are available locally")
