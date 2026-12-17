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
    """Find and hash the referenced config even when BuildKit only returns an index digest."""
    manifest = []
    configs = {}
    with tarfile.open(fileobj=stream, mode="r|", bufsize=1024 * 1024) as archive:
        for entry in archive:
            if not entry.isfile():
                continue
            if entry.name == "manifest.json":
                manifest = json.load(archive.extractfile(entry))
            elif entry.size <= 8 * 1024**2 and re.fullmatch(
                    r"blobs/sha256/[a-f0-9]{64}|[a-f0-9]{64}\.json", entry.name):
                data = archive.extractfile(entry).read()
                if not data.lstrip().startswith(b"{"):
                    continue
                config = json.loads(data)
                if "rootfs" in config:
                    configs[entry.name] = ("sha256:" + hashlib.sha256(data).hexdigest(), config)
    if len(manifest) != 1 or manifest[0]["Config"] not in configs:
        raise ValueError("expected one image with a config")
    name = manifest[0]["Config"]
    actual, config = configs[name]
    if actual.split(":")[1] not in name or (digest is not None and actual != digest):
        raise ValueError("image config digest mismatch")
    if config["rootfs"]["diff_ids"] != layers:
        raise ValueError("image config and inspected RootFS layers disagree")
    return actual


def config_digest(docker, candidate, layers, expected=None):
    with subprocess.Popen([*docker, "image", "save", "--", candidate], stdout=subprocess.PIPE) as process:
        digest = _check_archive(process.stdout, expected, layers)
        while process.stdout.read(1024 * 1024):
            pass
        if process.wait():
            raise RuntimeError("Docker image export failed")
        return digest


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
            config_digest(docker, candidate, layers, digest)
        return dict(config_digest=digest, layers=layers, daemon_id=candidate)
    raise ValueError("none of the pinned image IDs are available locally")
