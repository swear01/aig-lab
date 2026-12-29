# Overview

## What This Is
Should a strong model write a circuit minimization program, or solve each case itself? Method A is a software search that calls no model at run time. Method B (Freehand) lets the model work on each case directly, with A's program available. Both turn a function into an equivalent AIG and are scored on the whole front of AND count against depth.

The comparison is in development: its cases were seen while A was built, so results cannot support or reject the main hypothesis. See the [proposal](./proposal.md#寫程式還是直接解題) and [protocol](./protocol.md#寫程式與直接解題). Current work is tracked in [issue #142](https://github.com/swear01/aig-lab/issues/142).

## Key Concepts / Domain
- **Front**: for each depth limit, the fewest ANDs of any verified circuit within it. `harness.front_score` weights shallow depths more; 0 is best, 1 is worst.
- **Virtual best**: the best front over all entrants and known solutions, frozen before scoring.
- **Kit**: the pinned copy of A's search program that B receives, without circuits, scores or case names. See the [environment](./environment.md#直接解題試跑).
- **Refusal**: the provider declines a request. The run ends, is scored on its submitted circuits and is never repeated.
- **Infrastructure error**: a failure of the runner, container, limits or verifier. Never scored as a model failure.

## Earlier Studies
Both are closed to dispatch and keep their own rules.
- **E series**: researcher-assisted versions of the tool environment (E0 to E3), compared on the same cases. See the [closeout](./e3-results.md).
- **Astra study**: an outer loop in which the model changes its own environment between frozen snapshots. Stopped by the user before its final evaluation was complete, so it has no result. See the [runbook](./astra-run.md).

## External Resources
- IWLS 2026 contest benchmarks: https://github.com/alanminko/iwls2026-ls-contest
