# Plan

## In Progress
- First E0 development batch ([issue #5](https://github.com/swear01/aig-lab/issues/5)): paused after the resource misconfiguration; existing results are diagnostic only.

## Next Up
1. Migrate the E0 batch driver, adapters and image builds into `harness/`, reading all parameters from `configs/`.
2. Rerun one case per model with `configs/resources/e0-cpu.json` (and `e0-gpu.json` once the GPU image is ready) and confirm zero infrastructure failures.
3. Rerun the full 15 × 2 development batch (Luna, Opus) under the corrected configuration. DeepSeek Flash is excluded until its gateway is fixed and will be rerun under a separate config.
