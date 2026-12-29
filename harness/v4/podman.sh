#!/bin/bash
# Keep the v1 broker separate from any other project using Podman.
set -eu
export CONTAINERS_CONF="$PWD/configs/agentq/v4-containers.conf"
export TMPDIR="$PWD/../tmp"
mkdir -p "$TMPDIR"
exec podman --root "$PWD/../store" --runroot "$PWD/../run" --tmpdir "$PWD/../libpod" "$@"
