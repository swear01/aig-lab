#!/bin/bash
# Make the image without logic synthesis or SAT software from the Freehand image: clean-image.sh SOURCE TAG. Python 3 with
# NumPy, g++, make and the usual Linux programs stay. Everything that this project added lies in the removed paths.
set -euo pipefail
name=clean-$$
docker create --name "$name" "$1" true >/dev/null
trap 'docker rm "$name" >/dev/null' EXIT
docker export "$name" | tar --delete --wildcards --no-wildcards-match-slash -f - opt 'root/.loca*' usr/local/bin/lsils-cxx 'usr/local/lib/python3*/dist-packages/aig_lab.pth' .dockerenv |
docker import --change 'ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' --change 'WORKDIR /work' - "$2"
