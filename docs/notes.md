# Notes

## Gotchas
- tmpfs mounts count toward the container memory limit; `resources.validate` rejects profiles whose tmpfs plus shm leave no room.
- A low `pids` limit makes `docker exec` itself fail with `OCI runtime exec failed ... Resource temporarily unavailable`. That is an infrastructure error, not a model error.
- `--gpus` takes CSV; multiple devices need inner quotes (`"device=0,1"`). `resources.docker_args` handles it.

## Decision Log
- 2026-12-18: The first E0 development batch (issue #5) reused the pilot's 1 CPU / 512 MiB / 32-pid container although `environment.md` specified 4 CPU / 16 GiB / GPU. 73% of Opus tool calls failed on the pid limit, so that batch is diagnostic only. Response: limits moved to `configs/resources/`, CLI defaults removed, pre-batch smoke check and harness-in-repo rules added to `AGENTS.md`.
