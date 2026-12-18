# Plan

## In Progress
- E1 development: phases A and B (see [docs/e1-proposal.md](./e1-proposal.md)) and the fixes from exploration (#29, #30, #33, #34) are merged.
- Provider request retry (#32) is merged: each batch config sets `provider_retry`, and retries are recorded apart from model results and infrastructure errors.
- Exploration round 4 is running on the images and harness of main 49f35b9. It is the first live test of the request retry.

## Next Up
1. Development comparison of E1 against E0:
   - First build an E0-versus-E1 comparison tool. `harness.compare` compares effort settings on the same image and cannot pair E0 with E1.
   - Then rerun the E0 development batch with the current e0-dev config, which sets `provider_retry`, and run the full E1 development batch on the same machine with its own config: the same 15 cases under the same conditions.
   - E0 development batch 2 cannot be the baseline. Its records have no `provider_retry`, because it ran with the host's unrecorded pi retries.
   - The machine has four slots, so both batches can be scheduled together.
   - The formal comparison still runs on the held-out cases.
2. DeepSeek Flash rerun: the user decides whether to rerun it. [Issue #10](https://github.com/swear01/aig-lab/issues/10) must be resolved first.
3. E1 phase C (E1-6): waits on a user decision.
