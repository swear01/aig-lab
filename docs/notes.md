# Notes

## Gotchas
- tmpfs mounts count toward the container memory limit; `resources.validate` rejects profiles whose tmpfs plus shm leave no room.
- A low `pids` limit makes `docker exec` itself fail with `OCI runtime exec failed ... Resource temporarily unavailable`. That is an infrastructure error, not a model error.
- `--gpus` takes CSV; multiple devices need inner quotes (`"device=0,1"`). `resources.docker_args` handles it.

## Decision Log
- The first E0 development batch (issue #5) is diagnostic only. The container's PID limit prevented tool execution. Load limits from `configs/resources/` and verify each model's cgroup and tool calls before dispatching a full batch.
