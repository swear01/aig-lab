# Overview

**2026-12-22｜[E3 已停止派題](./e3-results.md)。[Astra Medium](./plan.md) 尚未開跑。未經使用者明確通知，不得啟動模型、續派或補跑。**

## What This Is
Can an LLM improve its own problem-solving environment? The Astra study compares frozen environments on unseen function families under a fixed solving budget. The existing E series compares researcher-assisted versions. See the [proposal](./proposal.md).

## Key Concepts / Domain
- **Inner loop**: the solving LLM gets one case (semantics, `function.py`, bit order, depth target) and freely writes or changes tools. It never sees private truth tables, other runs, or research notes.
- **Outer loop**: Astra uses development records to change the environment for the next snapshot. Researchers maintain the harness and independent evaluation, audit changes and record interventions. Held-out results stay isolated.
- **E0 / E1**: frozen starting environments. Paired per model, same budget and permissions. See [protocol](./protocol.md).
- **Infrastructure error**: a failure of the runner, Docker, limits or verifier. Never scored as a model failure.

## External Resources
- IWLS 2026 contest benchmarks: https://github.com/alanminko/iwls2026-ls-contest
