# OTA Diagnostic Simulator

An independent, synthetic educational project exploring how an OTA update technician can
tell three identical-looking “50%” situations apart:

- **A — actual transfer stall:** fresh telemetry, still connected, zero throughput and no
  retained-byte progress.
- **B — stale progress display:** bytes keep advancing while the owner-facing percentage
  stays frozen, so the reported display and reconstructed progress disagree.
- **C — missing telemetry:** the last report says 50%, but the current transfer state is
  unknown. A stale value is not evidence of a stall.

All vehicles, identifiers, versions, telemetry, schedules and outcomes are synthetic. This
is an independent educational project and is not a Tesla product or affiliated with Tesla.
This project does not control any vehicle and uses no real credentials, VINs, APIs or
private data.

## Current milestone: M1 deterministic core

M1 provides a pure Python implementation of the vehicle state machine, deterministic virtual
clock, measurement model, observation allowlist and isolated diagnostic engine. It stops
before the database, HTTP API and browser UI. Milestone scope and review state are recorded
separately from the code.

- Package boundary and input contract: [docs/architecture.md](docs/architecture.md)
- Complete OTA edge table: [docs/state-machine.md](docs/state-machine.md)
- Clock, tick order and units: [docs/clock-and-tick.md](docs/clock-and-tick.md)
- Policy thresholds, recovery and limitations: [docs/diagnostic-policy.md](docs/diagnostic-policy.md)
- Requirement-to-test map: [docs/test-matrix.md](docs/test-matrix.md)
- Exact local toolchain status: [docs/toolchain.md](docs/toolchain.md)

## Reproduce M1

Requires CPython 3.12.13 and uv 0.12.3. From a clean checkout:

```bash
uv sync --frozen
./scripts/check-m1.sh
```

`scripts/check-m1.sh` runs the lock check, Ruff lint and format checks, and the complete
`pytest` suite.

The deterministic fixtures run entirely in memory with no database, server, browser or
network service. The shared tests cover the healthy path and the A/B/C core cases, including
recovery. Timing examples are in [docs/clock-and-tick.md](docs/clock-and-tick.md).

## Toolchain pin status

Python 3.12.13, uv 0.12.3 and PostgreSQL 16.14 are available on the authoring host. Node
22.24.0 and Docker Compose v2 were not installed; no system software was installed and Node
24 was not substituted. Those environment checks are recorded as blocked in the Worker
ledger rather than claimed as complete. See [docs/toolchain.md](docs/toolchain.md).

## Working rules used in development

- Diagnostics receives only delivered observations, a read-only policy and evaluation time.
- No scenario name, seed, injected fault timing or private simulator state enters it.
- Findings describe observable symptoms or observability gaps, not invented root causes.
- Measured results are recorded only after executing the relevant command.
- Tests are changed as implementation evidence, not weakened to obtain a green run.
