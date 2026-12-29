#!/bin/bash
# bash harness/v4/image.sh CLEAN_TAG BUILD_DIR TAG CLEAN_IMAGE_ID
set -euo pipefail
test "$(docker inspect --type image -f '{{.Id}}' "$1")" = "$4"
# No source tree, client settings or extra runtime libraries in the context.
printf 'FROM %s\nCOPY --chmod=755 aig /usr/local/bin/aig\n' "$1" >"$2/Dockerfile"
tar -C "$2" -cf - aig Dockerfile | docker build --network none -t "$3" -
