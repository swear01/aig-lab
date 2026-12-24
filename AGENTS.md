## AIG Lab Rules

- Dispatch hold (2026-12-22): E3 is closed. Keep drain markers, preserve incomplete runs and never backfill them. Do not start or resume any model experiment until the user explicitly authorizes launch. Preparation, audit and model-free tests may continue. Dispatch and utilization rules below apply only within an authorized active batch.
- One exception (user, 2026-12-25): the Freehand pilot in `configs/agentq/freehand.json`, Claude Opus 5.6 only, on its 15 development cases, 5 runs each, 75 runs, run by `agentq` and not by the shared queue. Subscription only, up to 100% of it, never paid overage or an API. The user's words: 「嗯，我覺得可以跑更多組吧，反正我現在訂閱額度還很夠，你想跑就盡量跑這樣子，跟他講，跑到一百趴都沒有關係，現在你就當作是無限的就好。」 The same terms cover the second batch in `configs/agentq/freehand-extended.json`, 26 more cases, 5 runs each, 130 runs (user, 2026-12-25): 「然後不只跑十五題，可能每一個 family 都可以跑更多題之類的……反正我現在 token 超多，你直接跑到一百趴都沒有關係。」 Every other model experiment stays on hold.

- The research plan is authoritative: `docs/proposal.md` → `docs/protocol.md` → `docs/environment.md`. Before building or running any experiment, read the sections that govern it and cite them in the batch record. If code and plan disagree, stop and fix one of them; never silently pick the code.
- No experiment parameter lives in code. Resources (CPU, memory, pids, tmpfs, GPU), image, models, effort, time limits, turns, case lists and depth targets come from files under `configs/` or explicit CLI arguments recorded in `run.json`. Code may only hold verifier format bounds. Do not add defaults for these.
- `configs/resources/smoke.json` is for unit tests only. Experiments use `e0-cpu.json` / `e0-gpu.json` or a reviewed successor.
- All experiment code (batch drivers, adapters, image builds, audits) lives in this repo under `bench/` or `harness/`. Never run a batch from code that exists only in `/var/tmp`. Private data (truth tables, transcripts, candidates, run outputs) stays out of git, under `/var/tmp/aig-lab/<batch>/`.
- Record the host, commit, verified image digests and batch configuration (including models, effort, billing and resources) in `batch.json`. Reuse and cite the last passing smoke on that host only if all match. Otherwise check each model's first run in the actual batch as it finishes. Fill dedicated slots immediately and keep dispatching as slots free up. In Flash `shared_compute`, fill the configured agent capacity within the host memory limit and allocate compute slots on demand. These runs count toward results. Never schedule a separate smoke batch.
- Check container health, cgroup limits against the profile, pids and memory events, Docker exec and billing/organization. Report infrastructure failures separately and halt dispatch on the affected host. Keep other hosts running. The registered CPU overcommit profile may set aside and retry an isolated host memory pressure interruption within its configured retry budget. Audit model-caused memory exhaustion as a model result and continue.
- Ordinary Luna, Sonnet and Haiku runs share one queue across registered hosts. A round covers each case/model once. Use the merged frozen version and commit pinned for the round. Open the next round as soon as all combinations have been assigned. Switch pins at that boundary while keeping in-flight runs on their original commit. Recover failed leases on their original pin. Keep Astra, one-hour trials and Flash separate.
- Audit each leased attempt on its host and publish only complete rounds. Keep host, CPU model, slot type, GPU mode and memory cap per run. Pool only compatible resource and scheduling groups. Never rerun old versions for pairing.
- The host GPU is shared with other projects. Follow the batch GPU sharing policy. For shared runs record GPU contention and stop on missing devices or failed `nvidia-smi` queries.

## Project Docs
- Overview: docs/overview.md
- Structure: docs/structure.md
- Notes: docs/notes.md
- Plan: docs/plan.md
- Roadmap: docs/roadmap.md
