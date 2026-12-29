# Plan

## Current work

[Issue #142](https://github.com/swear01/aig-lab/issues/142) lists every active task and links to its issue. Status is kept there, not here.

- The study compares software search (A) with direct solving (B). The [proposal](proposal.md#寫程式還是直接解題), [protocol](protocol.md#寫程式與直接解題) and [environment](environment.md#直接解題試跑) govern it.
- Model runs need explicit user authorization. The authorized batches are listed in [AGENTS.md](../AGENTS.md) and the protocol. Software search calls no model.
- E3 dispatch is closed. Keep the drain markers and incomplete work intact, and do not resume or backfill. See the [audited results](e3-results.md).
- The Astra study was stopped by the user on 2026-12-29. Its final evaluation is incomplete and will not run. The sealed data stays sealed and supports no conclusion. The [runbook](astra-run.md) describes its procedure.

## Historical E-series operations

The following notes describe prior decisions. They do not authorize dispatch.
- Each version (E0, E1, E2, …) owns its image and all environment text in `configs/versions/<version>/`. After current batches drain, idle slots join [shared rounds](./protocol.md#共用輪次). Ordinary rounds each pin one merged commit and version across all participating hosts. Activate a newly frozen version for the next round as soon as all work in the current round has been issued. Keep machines busy during outer-loop development and PR review.
- Pool complete rounds across hosts within a version, resource profile, slot type and scheduling mode. Compare the same task and model under the same yardstick, using existing results for earlier versions. Leave missing comparisons unpaired without rerunning old versions. Keep each run's host and CPU model (Core i9-13900K or i9-14900K) for later checks of host effects.
- Reuse the last passing smoke on a host only when the commit, image digests, batch configuration and host match. Otherwise check each model's first run in the actual batch. Fill the configured capacity and count those runs normally. See [execution checks](./environment.md#執行與驗收).
- E0 development batch 4 ran on main 1f0b585 with the e0-dev config (batch 3 stopped on a memory event and is not used). Its baseline records predate `task_sha256` and pair through the reproducible-prompt exception in the protocol.
- Sonnet (`claude-sonnet-5-5`, effort high) replaced opus. Opus often filled environment gaps on its own, which hid the differences between versions. Compare sonnet only with other sonnet runs. Retain the finished opus batches for tool analysis.
- Starting with E3, the three-model batches use luna, sonnet and haiku (`claude-haiku-5-5`, effort high). For E0 comparisons, use the existing [haiku baseline](../configs/batches/e0-dev-haiku.json).
- Isolation evidence: each Claude call records the init fields `skills`, `slash_commands`, `plugins`, `agents` and `additional_directories`, and stops as an infrastructure error if a skill, slash command or non-builtin plugin was loaded.
- Auto-compaction: every client compacts at 400K tokens (`auto_compact_tokens`), or at its own window when that is smaller (luna, 272K). No earlier call exceeded about 131K context, so earlier batches still pair.
- Billing: each model can switch between subscription and the user's personal-org API keys in config only. Budgets, prices and the private ledger are set in [billing.json](../configs/billing.json); runs fall back to subscription when the budget or credit runs out.
- DeepSeek Flash keeps high effort and a one-hour deadline including queue time. Compare Flash runs only within the same scheduling mode. Luna, sonnet and haiku keep dedicated slots.
- The [one-slot pilot](../configs/batches/e3-flash-pilot.json) used three Flash agents. Queueing consumed more than half of their combined wall time. The [four-slot batch](../configs/batches/e3-flash-shared.json) requests two agents per slot, capped by [available host memory](./environment.md#flash-共用運算槽). Reassess queue wait and cgroup CPU use after rollout.
- Schedule DeepSeek Flash on its own track in free slots using the latest frozen version. Flash may fall behind; sonnet and luna never wait for it. [Issue #10](https://github.com/swear01/aig-lab/issues/10) is closed: the stalled root-directory glob was the model's own call and used its own time budget, so there is no per-call tool time limit.
- Findings so far: Luna stays with truth-table graphs and local optimizers, stops at the first valid graph or on marginal gains, and leaves depth slack unused, while Opus writes word-level designs 5–30x smaller. This is a research result about the environment's gaps (see the wiki batch log). On ex294 both models beat the contest reference by about 12x (checked equivalent). No model rebuilt a supplied tool in E0 development batch 2 or exploration round 4.

## Historical E-series development notes
1. Use `harness.versions` to compare the latest frozen version with the previous version and E0 as results arrive.
2. E2, frozen when E3 merged ([e2-explore.json](../configs/batches/e2-explore.json)):
   - First priority: keep the build trees of ABC, Yosys and aig in the image so that a one-file change rebuilds in seconds, and document the sources, the copy step, the rebuild time and a worked example. Exploration rounds count rebuild attempts per model.
   - Done in the image: a depth-budgeted area search tool (`aigsearch`) and generic word-level component generators (`aigwords`, no case-specific examples). Whether solvers use them is measured in exploration rounds.
   - Strategy text in the E2 prompt: the AND count is the score and the depth limit only a ceiling, build from the function's word-level structure where it has one, run long searches in the background (`aigsearch`), and change a tool when it lacks something. Generic, with no case-specific content.
3. E3, developed on the newest version ([e3-explore.json](../configs/batches/e3-explore.json), same yardstick as E2): composable blocks (`aigblocks`) with `aigsearch` rewritten as an editable example made of them. Exploration rounds record which blocks each model calls, and whether it combines them or edits the scripts.
4. E1 phase C (E1-6): waits on a user decision.
5. External improvement loop, environment gap list: model-caused memory exhaustion is a lead for the next version. The batch audit records the model, case, peak process count, `oom`/`oom_kill`/`max` counts and calls marked `memory_exhausted`. The batch continues. Possible gaps: no background job management, no guidance on parallelism, and the `aigsearch --jobs` default. The next version decides whether to act on it. Second gap: across three E2 rounds no model modified or read `aigsearch`, although the prompt told them to change a tool that lacks something; prompting alone did not move them. E3 tests whether composable blocks and an explicitly editable example do.
   - Second source: tools that a stronger model writes for itself (classes, generators, checkers, search loops). Stronger models are not used to pair versions, but each self-built tool with no counterpart in the environment is a gap candidate for the next version. The first inventory covers opus's 135 existing E0, E1 and E2 runs. Gap candidates, each with no counterpart in the environment or the E3 blocks (runs that built it in parentheses):
     - a harness that builds parameterized design variants, optimizes and checks each, and tabulates size and depth (50);
     - a check of a word-level behavioural model against the reference function before a circuit is built (62; partly covered);
     - function analysis probes beyond symmetry detection, such as support, linearity and value distribution (38);
     - arrival-time-aware construction, i.e. trees and gates that account for input depth (25);
     - exact or minimum synthesis of small subfunctions (22; rarely in the best submission);
     - network-level resubstitution or cut rewriting beyond the command-line passes (8).
   - Adoption gap, separate from coverage: supplied tools are often rewritten even when present. The word-level generators were used in 2 of 30 runs where they existed, and 42 of the 59 runs that called the area search also wrote their own flow loop. Counts come from pattern matching with spot checks; whether a tool reached the best submission is inferred from file reads and writes.
