#!/bin/bash
# Make a small CPU-only copy of the tool image: image.sh SOURCE TAG. No file is added; GPU tools, the project's own
# notes and the unused Python tree are left out.
set -euo pipefail
name=slim-$$
docker create --name "$name" "$1" true >/dev/null
trap 'docker rm "$name" >/dev/null' EXIT
docker export "$name" | tar --delete --wildcards --no-wildcards-match-slash -f - \
    'usr/local/cuda*' opt/nvidia opt/python 'opt/eda/README.txt' 'opt/eda/SHA256SUMS' 'opt/eda/packages.tsv' \
    opt/eda/bin/aig opt/src/aig opt/src/build-aig opt/src/SHA256SUMS.sources usr/local/bin/nsys usr/local/bin/rebuild \
    NGC-DL-CONTAINER-LICENSE 'cuda-keyring*' .dockerenv |
docker import --change 'ENV PATH=/opt/eda/bin:/opt/cmake/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
    --change 'ENV ABC=/opt/eda/bin/abc' --change 'ENV ABC_RC=/opt/src/abc/abc.rc' --change 'WORKDIR /work' - "$2"
