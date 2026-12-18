# Plan

## In Progress
- E1 development: phases A and B (see [docs/e1-proposal.md](./e1-proposal.md)) and the fixes from exploration (#29, #30, #33, #34) are merged.
- Provider request retry (#32) is merged: each batch config sets `provider_retry`, and retries are recorded apart from model results and infrastructure errors.
- Exploration round 4 is running on the images and harness of main 49f35b9. It is the first live test of the request retry.

## Next Up
1. Development comparison of E1 against E0. E0 development batch 2 has no `provider_retry` in its records (it ran with the host's unrecorded pi retries), so `harness.compare` cannot pair it with E1. First rerun the E0 development batch with the current e0-dev config (which sets `provider_retry`) on the same machine as the full E1 development batch: the same 15 cases under the same conditions, with E1's own config. Then pair the two batches with `harness.compare`. The machine has four slots, so both batches can be scheduled together; the rerun also gives E0 a clean baseline. The formal comparison still runs on the held-out cases.
2. DeepSeek Flash rerun: the user decides whether to rerun it. [Issue #10](https://github.com/swear01/aig-lab/issues/10) must be resolved first.
3. E1 phase C (E1-6): waits on a user decision.
