#!/bin/bash
# Diagnostic only. Pass an empty private job directory outside any repository.
set -eu
umask 077
job=$(cd "$1" && pwd)
mkdir "$job/model"
cd "$job/model"
export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1
timeout 240 claude -p --permission-mode auto --model claude-opus-5-5 \
  --setting-sources project --strict-mcp-config --disable-slash-commands \
  --no-session-persistence --tools "" --output-format json \
  --system-prompt "Generate a circuit from the supplied function. Return just the requested program." \
  < ../task.txt > ../model.json
