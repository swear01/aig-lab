#!/bin/bash
# From repo root: bash harness/v4/build.sh ENGINE_SOURCE BUILD_DIR
set -euo pipefail
mkdir -p "$2"
cmake -S "$1" -B "$2" -DAIG_CPU_ONLY=ON -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_PROJECT_AIG_INCLUDE="$PWD/harness/v4/entry.cmake"
cmake --build "$2" --target aig
strip "$2/aig"
