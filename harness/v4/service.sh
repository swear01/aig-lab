#!/bin/bash
# One private Podman API for the lifetime of the check or broker.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
state=$(mktemp -d "$PWD/api.XXXXXXXX")
export V4_API="$state/sock"
mkfifo "$state/events"
bash harness/v4/podman.sh --log-level=info system service --time=0 "unix://$V4_API" 2>"$state/events" &
pid=$!
trap 'kill "$pid" 2>/dev/null || :; wait "$pid" || :' EXIT
exec 4<"$state/events"
while IFS= read -r -t 30 line <&4; do
    echo "$line" >>"$state/log"
    if [[ $line = *"API service listening"* ]]; then
        cat <&4 >>"$state/log" &
        "$@"
        exit
    fi
done
exit 1
