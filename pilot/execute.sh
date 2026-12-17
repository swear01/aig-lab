#!/bin/bash
# Run the model's Python in a networkless container, then verify on the host.
set -euo pipefail
umask 077
job=$(cd "$1" && pwd)
truth=$(realpath "$2")
image=$(docker image inspect --format '{{.Id}}' "${3:-python:3.12-slim}")
mkdir "$job/check"
cd "$(dirname "$0")/.."
printf '%s\n' "$image" > "$job/check/image"
python3 -c 'import sys,json
d=json.load(sys.stdin)
if d.get("is_error") or not d.get("result"):
    sys.exit("failed model response")
print(d["result"])' < "$job/model.json" > "$job/check/solver.py"
name="aig-lab-$(basename "$job")-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
timeout 40 docker run --rm -i --name "$name" --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --cpus 1 --pids-limit 32 --memory 512m \
  --user 65534:65534 --workdir /tmp --entrypoint python3 "$image" -I -B - \
  < "$job/check/solver.py" 2>/dev/null | head -c 8388609 > "$job/check/out.aag"
(ulimit -v 1048576; timeout 30 python3 -m pilot.check "$job/check/out.aag" "$truth") | tee "$job/check/verdict.json"
