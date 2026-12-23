# OTA Diagnostic Simulator

Three vehicles appear to be stuck at 50% during an OTA update, but delivered evidence supports three different conclusions: the transfer has stalled, the owner display is behind the download, or there is not enough current data to tell.

**[Open the interactive demo](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)** — an interactive replay of recorded diagnostic engine output with synthetic vehicle data. It is not live monitoring.

[![Recorded comparison page at t = 600 s, desktop light theme](docs/images/compare-1440-light.png)](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)

| Condition | What the delivered evidence shows | What the page concludes |
|---|---|---|
| Transfer stall | Fresh reports, still connected, zero throughput and retained bytes frozen since t = 400 s | **Download stalled** — check fresh telemetry and connectivity, then observe the next two reports |
| Display behind the download | Received bytes keep advancing to 75% while the owner display stays at 50% | **Display behind the download** — compare the owner display with reconstructed received progress |
| Missing telemetry | No report after t = 400 s; the last report is 200 s old at the barrier | **No current reports** — current values are unknown; ask the owner to reconnect and wait for two fresh reports |

Run the recorded comparison page locally:

```bash
./scripts/demo.sh
```

It requires Node 22.24.0 on `PATH`; the script checks the runtime, installs the locked packages, builds the page, serves it on `127.0.0.1` only and prints the address (default `http://127.0.0.1:4173/ota-demo/`).

## What is recorded on this page

This is an interactive replay of **recorded diagnostic engine output using synthetic vehicle data**. The recording is produced by `scripts/export_demo.py` from the real deterministic engine and committed under `frontend/public/recording/`. It contains only what was observed: delivered vehicle reports, diagnostic results and events, the three vehicle summaries, the version of the engine and policy that produced them, and the observed outcomes. It contains no scenario, seed, injected fault, true stage or state, private reason or runner-only field.

- The page opens at the t = 600 s observation barrier, paused. A visitor sees the three conclusions without clicking.
- Playback uses a virtual clock with 10x, 30x and 60x speeds, checkpoints at 0, 400, 600 s and the end, and a change-order control. At t = 400 s all three vehicles report the same values and no finding is open.
- The recording is split: playback requests the part after 600 s only when it passes 600 s. Going back to 600 s or 400 s hides later data again.
- The page reads the recording directly. A finding's title, tint, key evidence and wording come from its finding code, never from its position or a vehicle name. No vehicle code, scenario or expected diagnosis is hardcoded.
- `SYN-VEH-101`/`102`/`103` are neutral, content-hash-ordered vehicle codes. They are not case labels.

Read [docs/frontend.md](docs/frontend.md) for the folder boundaries, data flow, the live-adapter seam and regeneration instructions.

## What exists

- The deterministic Python engine: state machine, virtual clock, measurement model, observation allowlist, diagnostic policy 1.0.0 and explainable findings. See [docs/architecture.md](docs/architecture.md), [docs/state-machine.md](docs/state-machine.md), [docs/clock-and-tick.md](docs/clock-and-tick.md) and [docs/diagnostic-policy.md](docs/diagnostic-policy.md).
- PostgreSQL storage, owner/app/technician roles, six security-barrier technician views, migrations `0001_initial`, `0002_function_defaults` and `0003_runner_recovery`, seed and read/create HTTP API. See [docs/database.md](docs/database.md).
- A durable runner: one database owner epoch, one atomic transaction per simulated second, checkpoint and rule memory at every tick, `POST /sessions/{id}/start` and `/resume`, and restart/database-loss recovery with explicit `RESTART_PAUSED` reasons. A second server fails safely on the ownership lock. It runs one Uvicorn worker and restores accepted reports, findings and events from their rows rather than from the checkpoint. See [docs/runner-recovery.md](docs/runner-recovery.md).
- The recorded comparison page described above, built with React 19, TypeScript, Vite and small SVG charts.

The engine regression suite is separate from the recorded page. Executed 200 deterministic regression sessions across four predefined OTA scenarios, validating 2,400 expected conditions. Each scenario runs 50 times with identical results; this is a regression test, not 200 operating conditions and not a concurrency test. See [docs/batch-run.md](docs/batch-run.md).

## What does not exist yet

There is no pause, cancel or speed-change control, no resource-limit handling, no Server-Sent Events stream, no history/live/overview/report pages, no fleet analytics, no Lab UI and no browser workflow beyond the recorded comparison. The runner has start and resume only; controls and limits are later work. The recorded page does not connect to the API, a vehicle, hardware or the network; it reads committed files only. See [docs/frontend.md](docs/frontend.md) for the live-adapter seam a future live source would use.

## Run the checks

Requires CPython 3.12.13, uv 0.12.3, Node 22.24.0 with npm 10.9.9, and PostgreSQL 16.14 as recorded in [docs/toolchain.md](docs/toolchain.md). All databases in tests are temporary and named `_test`.

```bash
uv sync --frozen
./scripts/check-m1.sh                   # tests that need no database
./scripts/check.sh                      # Ruff, lock and full backend suite with temporary PostgreSQL
cd frontend
npm ci
npm run lint && npm run format:check && npm run typecheck && npm test && npm run build
npx playwright install chromium         # once per machine
npm run playwright                      # browser tests against built files
```

`./scripts/check.sh` runs Ruff, the lock check and the complete backend suite against a temporary PostgreSQL, including the long real-process `kill -9` and database-crash tests. It does not measure coverage, and CI does not call it; CI runs its own coverage command and puts those long process tests in a dedicated `runner-process` job (the normal backend job selects `-m "not runner_process"`). The suite includes the recorded-export byte comparison. Frontend lint, formatting, typecheck, unit tests, build and Chromium browser tests run in the frontend CI job.

The local API is documented at `/docs` and served under `/api/v1` once the database commands in [docs/database.md](docs/database.md) are run. Start one Uvicorn worker only: the ownership advisory lock and epoch refuse a second owner against the same database. The runner's single-process limit, restart and database-outage procedure are documented in [docs/runner-recovery.md](docs/runner-recovery.md). The deterministic engine fixtures and the recorded page need no database, server, browser or network service. Timing examples are in [docs/clock-and-tick.md](docs/clock-and-tick.md); the requirement-to-test map is [docs/test-matrix.md](docs/test-matrix.md).

## Synthetic data and scope

All vehicles, identifiers, versions, telemetry, schedules and outcomes are synthetic. This is an independent educational project and is not a Tesla product or affiliated with Tesla. This project does not control any vehicle and uses no real credentials, VINs, APIs or private data. No finding claims a root cause, no hardware is involved and nothing here is measured technician performance.

## Design invariants

- Diagnostics receives only delivered observations, a read-only policy and evaluation time.
- No scenario name, seed, injected fault timing or private simulator state enters it.
- Findings describe observable symptoms or observability gaps, not invented root causes.
- A value the engine marks as stale is shown as Unknown with its last known value and time; it is never shown as zero or as a current measurement.
- Conclusions follow finding codes and delivered data, not vehicle codes, column order or scenario labels.
