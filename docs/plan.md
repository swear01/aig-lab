# Plan

## In Progress
- Version cycle: research runs as E0, E1, E2, … Each version owns its image and all environment text in `configs/versions/<version>/`; batch configs hold only the fixed yardstick. Comparisons pair runs on the same task statement. E1 is frozen at the merge of this change: the round-4 environment on the image built from the `aig-lab` tool branches.
- E0 development batch 4 runs on main 1f0b585 with the e0-dev config (batch 3 stopped on a memory event and is not used). It is the E0 baseline; its records predate `task_sha256` and pair through the reproducible-prompt exception in the protocol.
- Model change: the Claude model in all batch configs is now sonnet (`claude-sonnet-5-5`, effort high) instead of opus; luna is unchanged. Opus often filled environment gaps on its own, which hid the differences between versions. This changes the yardstick: finished opus batches stay as they are and are not rerun, and sonnet needs its own baseline. Schedule: a sonnet E0 baseline first, then sonnet on the newest version. Batches already running keep opus; the next batch on each host switches.
- DeepSeek Flash runs on its own track with [e0-dev-flash.json](../configs/batches/e0-dev-flash.json), scheduled into free slots. Flash may fall behind; sonnet and luna never wait for it. [Issue #10](https://github.com/swear01/aig-lab/issues/10) is closed: the stalled root-directory glob was the model's own call and used its own time budget, so there is no per-call tool time limit.
- Findings so far: Luna stays with truth-table graphs and local optimizers, stops at the first valid graph or on marginal gains, and leaves depth slack unused, while Opus writes word-level designs 5–30x smaller. This is a research result about the environment's gaps (see the wiki batch log). On ex294 both models beat the contest reference by about 12x (checked equivalent). No model rebuilt a supplied tool in E0 development batch 2 or exploration round 4.

## Next Up
1. E1 development batch on athena with [e1-dev.json](../configs/batches/e1-dev.json), paired with E0 development batch 4 through `harness.versions`.
2. E2, developed by the exploration session on the newest version ([e2-explore.json](../configs/batches/e2-explore.json)):
   - First priority: keep the build trees of ABC, Yosys and aig in the image so that a one-file change rebuilds in seconds, and document the sources, the copy step, the rebuild time and a worked example. Exploration rounds count rebuild attempts per model.
   - Done in the image: a depth-budgeted area search tool (`aigsearch`) and generic word-level component generators (`aigwords`, no case-specific examples). Whether solvers use them is measured in exploration rounds.
   - Strategy text in the E2 prompt: the AND count is the score and the depth limit only a ceiling, build from the function's word-level structure where it has one, run long searches in the background (`aigsearch`), and change a tool when it lacks something. Generic, with no case-specific content.
3. E1 phase C (E1-6): waits on a user decision.
4. External improvement loop, environment gap list: model-caused memory exhaustion is a lead for the next version. The smoke and the batches record it (model, case, peak process count, `oom`/`oom_kill`/`max` counts, calls marked `memory_exhausted`) and no longer stop on it. Possible gaps: no background job management, no guidance on parallelism, and the `aigsearch --jobs` default. The next version decides whether to act on it.
   - Second source: tools that a stronger model writes for itself (classes, generators, checkers, search loops). Stronger models are not used to pair versions, but each self-built tool with no counterpart in the environment is a gap candidate for the next version. The first inventory covers opus's 135 existing E0, E1 and E2 runs. Gap candidates, each with no counterpart in the environment or the E3 blocks (runs that built it in parentheses):
     - a harness that builds parameterized design variants, optimizes and checks each, and tabulates size and depth (50);
     - a check of a word-level behavioural model against the reference function before a circuit is built (62; partly covered);
     - function analysis probes beyond symmetry detection, such as support, linearity and value distribution (38);
     - arrival-time-aware construction, i.e. trees and gates that account for input depth (25);
     - exact or minimum synthesis of small subfunctions (22; rarely in the best submission);
     - network-level resubstitution or cut rewriting beyond the command-line passes (8).
   - Adoption gap, separate from coverage: supplied tools are often rewritten even when present. The word-level generators were used in 2 of 30 runs where they existed, and 42 of the 59 runs that called the area search also wrote their own flow loop. Counts come from pattern matching with spot checks; whether a tool reached the best submission is inferred from file reads and writes.
