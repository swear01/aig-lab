# Structure

| Path | Contents |
|---|---|
| `AGENTS.md` | Agent rules. `CLAUDE.md` is a symlink to it. |
| `docs/` | Research plan (`proposal`, `protocol`, `environment`), benchmarks, tools, families, plus these agent docs. |
| `configs/resources/` | Container resource profiles. The only source of CPU, memory, pids, tmpfs and GPU limits. |
| `bench/` | Host-side runner (`run.py`), multi-turn calibration (`loop.py`), resource loading (`resources.py`), exhaustive verifier (`verify.py`). |
| `configs/batches/` | The fixed yardstick of a batch (models, effort, time limits, depth, case order, resource profile, CPU slots, provider retry) and the research version it runs. |
| `configs/versions/` | One folder per research version (e0, e1, e2, ...): the pinned image (`image.json`) and all environment text shown to the model (`environment.json`). Versions share nothing. |
| `configs/task.json` | Common E-series task statement. |
| `configs/research/` | Astra model, task, inner and outer contracts, base plan, stream schedule and generator configuration. |
| `harness/research*.py` | Study registration, snapshots, private partitions, post-freeze Python/RTL task generation, stream scheduling, audit and sealed comparison. See the [runbook](astra-run.md). |
| [`harness/`](../harness/README.md) | E0 development batch, model adapters, image packaging and offline audit. |
| [`agentq/`](agentq.md) | Standalone execution service for many concurrent agents on one host: light and heavy lanes, RAM ledger, clocks and recovery. Not used by the harness. |
| `configs/agentq/` | Its host configurations, synthetic load and small-model stress test. |
| `scripts/` | Generators, e.g. `generate_cases.py`. |
| `data/` | Public, checked-in data (IWLS widths, family audit). |
| `tests/` | `python3 -m unittest discover -s tests`. Docker tests skip without a local Docker and `python:3.12-slim`. |

Private run outputs live under `/var/tmp/aig-lab/<batch>/`, never in git.

## 推理強度配對

`python3 -m harness.compare BATCH_A BATCH_B --out NEW_DIR` 比對兩份已稽核的結果。同題、同模型、同主機及相同設定下的不同強度才計算差值，只用於同映像的強度比較。E0 對 E1 改用 `python3 -m harness.versions`，參考面積由 `python3 -m harness.refs` 產生，見[執行規格](./protocol.md#reward-與正式比較)。輸出為 `pairs.json` 與 `pairs.csv`。私有根目錄和輸出目錄都會解析符號連結，輸出必須留在私有根目錄內。
