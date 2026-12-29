#!/bin/bash
# SSH stdin owns this broker and the reverse Unix socket; no persistent daemon.
set -euo pipefail
umask 077
cd "$1"
test "$(sha256sum broker.json | cut -d' ' -f1)" = "$2"
state=$(mktemp -d "$PWD/worker.XXXXXXXX")
sock="$state/q"
if [[ $3 == /* && $4 == forward ]]; then sock=$3; fi
runtime=()
if [[ -n ${V4_API:-} ]]; then runtime=(--runtime "$V4_API"); fi
mkfifo "$state/events"
"$5" -B -m agentq "${runtime[@]}" --config broker.json --state "$state" --socket "$sock" 2>"$state/events" &
pid=$!
trap 'kill "$pid" 2>/dev/null || :; wait "$pid" || :' EXIT
# Drain the log after the startup message, keeping the pipe open throughout.
exec 3<"$state/events"
while IFS= read -r -t 30 line <&3; do
    echo "$line" >>"$state/log"
    if [[ $line = *"instance "*" ready" ]]; then
        cat <&3 >>"$state/log" &
        if [[ $4 == forward ]]; then
            echo ready
            cat >/dev/null
            exit
        fi
        ssh -oBatchMode=yes -oExitOnForwardFailure=yes -R "$3:$sock" "$4" 'echo ready; cat >/dev/null'
        exit
    fi
done
exit 1
