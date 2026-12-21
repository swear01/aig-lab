# BEGIN agents_rule-base
# Agent Rules

## Core Rules

- Default to autonomous execution: make and carry out the least-risky reasonable decisions for routine, reversible, in-scope work without asking.
- Own the requested outcome end to end. Do not stop after discovery, planning, partial implementation, or a progress update; continue through verification and safe in-scope fixes until complete or genuinely blocked.
- Necessary supporting changes to code, tests, fixtures, configuration, generated artifacts, and documentation are in scope. Unrelated refactors, cleanup, and features are not.
- Ask only for a concrete, material problem—missing input, a user-owned decision, or an unrequested destructive, irreversible, paid, or external action; never skip a required step for lack of approval—ask instead.
- Before asking, diagnose the issue and complete all safe, reversible, equivalent, in-scope work. If no concrete material problem exists, choose a reasonable default and continue.
- Do not ask merely because the work crosses files, functions, tests, fixtures, configuration, dependencies, or tools. Do not ask again for an action the user already explicitly requested or authorized.
- For substantive tasks, inspect relevant local files and instructions before modifying them; use authoritative docs or web sources when current or external facts matter. Explicit, trivial, unambiguous edits may proceed directly.
- If authoritative guidance is unavailable, use verified local evidence when sufficient; never invent code, paths, functions, APIs, behavior, or verification results.
- Equivalent tools and implementation methods may be substituted without asking when they preserve behavior, security, data safety, verification strength, target, and material cost. Otherwise report the issue and the decision needed.
- Never return dummy results, skip required verification, hide failures, or silently downgrade the requested scope.
- Retry an operation once when the failure appears transient; otherwise diagnose it and continue with safe, equivalent, in-scope alternatives when available.
- Match existing style, names, and patterns; keep changes minimal and add no dependencies or comments unless necessary for the requested result.
- Change requested behavior directly; do not add unrequested compatibility options.
- Before merging a PR, trigger a GitHub bot review with `github-pr-review-loop`; merge once it passes on the latest head. Local review is supplementary.

## Completion

- Run the smallest relevant verification that can prove the outcome, including live behavior when applicable; fix safe failures caused by the change.
- Never claim an unrun check passed. Report the concrete problem, safe alternatives tried, and exact decision needed when genuinely blocked.

## Memory and Documentation

- After substantive work, check for new durable, verified knowledge; use `shared-memory` only when there is useful knowledge to record.
- Update active docs only when durable behavior, API, CLI, or configuration changes; scan only affected documentation.
- Refresh and query-check QMD only when memory changes. Use `agents_rule archive` for intentional documentation archiving and `git mv` for tracked moves.
- Report files changed, documentation status, verification performed, and remaining risks or blockers.
# END agents_rule-base

## AIG Lab Rules

- Dispatch hold (2026-12-22): E3 is closed. Keep drain markers, preserve incomplete runs and never backfill them. Do not start or resume any model experiment until the user explicitly authorizes launch. Preparation, audit and model-free tests may continue. Dispatch and utilization rules below apply only within an authorized active batch.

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
