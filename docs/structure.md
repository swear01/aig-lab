# Structure

| Path | Contents |
|---|---|
| `AGENTS.md` | Agent rules. `CLAUDE.md` is a symlink to it. |
| `docs/` | Research plan (`proposal`, `protocol`, `environment`), benchmarks, tools, families, plus these agent docs. |
| `configs/resources/` | Container resource profiles. The only source of CPU, memory, pids, tmpfs and GPU limits. |
| `bench/` | Host-side runner (`run.py`), multi-turn calibration (`loop.py`), resource loading (`resources.py`), exhaustive verifier (`verify.py`). |
| `configs/batches/` | Model and run settings, image ID, resource profile selection, CPU slots and case order. |
| [`harness/`](../harness/README.md) | E0 development batch, model adapters, image packaging and offline audit. |
| `scripts/` | Generators, e.g. `family_pilot.py`. |
| `data/` | Public, checked-in data (IWLS widths, family pilot audit). |
| `pilot/` | Early single-request diagnostic. Superseded by `bench/`; kept for reference. |
| `tests/` | `python3 -m unittest discover -s tests`. Docker tests skip without a local Docker and `python:3.12-slim`. |

Private run outputs live under `/var/tmp/aig-lab/<batch>/`, never in git.
