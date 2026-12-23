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

## Current implementation

The repository provides a pure Python implementation of the vehicle state machine,
deterministic virtual clock, measurement model, observation allowlist and isolated diagnostic
engine. It does not yet include the database, HTTP API or browser UI.

- Package boundary and input contract: [docs/architecture.md](docs/architecture.md)
- Complete OTA edge table: [docs/state-machine.md](docs/state-machine.md)
- Clock, tick order and units: [docs/clock-and-tick.md](docs/clock-and-tick.md)
- Policy thresholds, recovery and limitations: [docs/diagnostic-policy.md](docs/diagnostic-policy.md)
- Requirement-to-test map: [docs/test-matrix.md](docs/test-matrix.md)
- Local toolchain facts: [docs/toolchain.md](docs/toolchain.md)
- Batch regression over 200 synthetic sessions: [docs/batch-run.md](docs/batch-run.md)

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

## Local toolchain

CPython 3.12.13, uv 0.12.3, Node 22.24.0 with npm 10.9.9, PostgreSQL 16.14, Docker client
29.10.2 with server 29.5.2, and Docker Compose v2.40.3 are available on the authoring host.
Node 22 is selected with a PATH prefix; Docker runs through Colima 0.10.3. See
[docs/toolchain.md](docs/toolchain.md) for exact versions and commands.

## Design invariants

- Diagnostics receives only delivered observations, a read-only policy and evaluation time.
- No scenario name, seed, injected fault timing or private simulator state enters it.
- Findings describe observable symptoms or observability gaps, not invented root causes.
