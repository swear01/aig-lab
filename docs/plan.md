# Plan

## In Progress
- E1 development: phases A and B (see [docs/e1-proposal.md](./e1-proposal.md)) and the fixes from exploration (#29, #30, #33, #34) are merged.
- Provider request retry (#32) is merged: each batch config sets `provider_retry`, and retries are recorded apart from model results and infrastructure errors.
- Exploration round 4 is running on the images and harness of main 49f35b9. It is the first live test of the request retry.

## Next Up
1. Full E1 development batch: the same 15 cases under the same conditions, compared pairwise against E0, with its own config; the E0 config does not change.
2. DeepSeek Flash rerun: the user decides whether to rerun it. [Issue #10](https://github.com/swear01/aig-lab/issues/10) must be resolved first.
3. E1 phase C (E1-6): waits on a user decision.
