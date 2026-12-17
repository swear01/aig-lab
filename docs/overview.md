# Overview

## What This Is
Research on whether a better tool environment helps an LLM synthesize smaller combinational AIGs, within a depth limit, from executable high-level functions. Each model is compared between the initial environment E0 and the improved environment E1. Full design: [proposal](./proposal.md).

## Key Concepts / Domain
- **Inner loop**: the solving LLM gets one case (semantics, `function.py`, bit order, depth target) and freely writes or changes tools. It never sees private truth tables, other runs, or research notes.
- **Outer loop**: researcher plus LLM read every record and improve the tool environment for the next frozen version.
- **E0 / E1**: frozen starting environments. Paired per model, same budget and permissions. See [protocol](./protocol.md).
- **Infrastructure error**: a failure of the runner, Docker, limits or verifier. Never scored as a model failure.

## External Resources
- IWLS 2026 contest benchmarks: https://github.com/alanminko/iwls2026-ls-contest
