# Plan

## In Progress
- E1 development: phases A and B (see [docs/e1-proposal.md](./e1-proposal.md)) and the fixes from exploration (#29, #30, #33, #34) are merged.
- Provider request retry (#32) is merged: each batch config sets `provider_retry`, and retries are recorded apart from model results and infrastructure errors.
- Exploration round 4 (images of main 49f35b9) is done: 30/30 verified, no infrastructure errors, both request retries recovered. It found no new tool defect. Luna often stops early or stays with truth-table graphs and local optimizers instead of structural designs. On ex294 both models beat the contest reference by about 12x (checked equivalent).
- Container memory exhaustion is recorded as a model result (#38); only the smoke stops on it.
- ABC and GPU aig are built from the `aig-lab` branches of swear01/abc and swear01/AIG instead of patch files.

## Next Up
1. Development comparison of E1 against E0:
   - The E0-versus-E1 comparison tool is merged (#37).
   - E0 development batch 4 reruns E0 with the current e0-dev config, which sets `provider_retry`, on main 1f0b585 (batch 3 stopped on a memory event and is not used). Then run the full E1 development batch on the same machine with its own config: the same 15 cases under the same conditions.
   - E0 development batch 2 cannot be the baseline. Its records have no `provider_retry`, because it ran with the host's unrecorded pi retries.
   - The machine has four slots, so both batches can be scheduled together.
   - The formal comparison still runs on the held-out cases.
2. DeepSeek Flash rerun on its own track with [e0-dev-flash.json](../configs/batches/e0-dev-flash.json): a smoke, then the E0 development batch, then E1, scheduled into free slots. Flash may fall behind; opus and luna never wait for it. Each finished Flash round is audited and paired with the opus and luna results of the same version. [Issue #10](https://github.com/swear01/aig-lab/issues/10) is closed: the stalled root-directory glob was the model's own call and used its own time budget, a model result under the protocol, so there is no per-call tool time limit.
3. E1 phase C (E1-6): waits on a user decision.
