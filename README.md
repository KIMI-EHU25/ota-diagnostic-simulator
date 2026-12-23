# OTA Diagnostic Simulator

[![CI](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions/workflows/ci.yml/badge.svg)](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Synthetic data only](https://img.shields.io/badge/data-synthetic%20only-8A8A8A)

> Three vehicles look stuck at **50 %** during an over-the-air (OTA) update.
> One has really stalled, one is only showing an old number, and one has stopped reporting.
> **How does a technician tell them apart without guessing?**

| Case | What the delivered evidence shows | Finding |
|---|---|---|
| **A. Transfer stall** | Fresh reports, still connected, zero throughput, no new bytes | `DOWNLOAD_STALLED` |
| **B. Frozen display** | Bytes keep arriving while the owner-facing percentage stays put | `PROGRESS_REPORTING_MISMATCH` |
| **C. Silence** | The last report said 50 %, then nothing | `TELEMETRY_STALE` (current state is *unknown*, not stalled) |

**Contents:** [Mind map](#mind-map) · [Processing logic](#processing-logic) · [What drives it](#what-drives-it) · [State machine](#vehicle-state-machine) · [Rules](#diagnostic-rules) · [Data isolation](#data-isolation) · [How it is built](#how-it-is-built) · [Run it](#run-it) · [Status](#status) · [Open resources](OPEN_RESOURCES.md)

---

## Mind map

```mermaid
mindmap
  root((OTA Diagnostic<br/>Simulator))
    Simulation
      State machine
      Virtual clock
      Fault injection
      Byte-level measurement model
    Observation
      Allowlisted fields
      Heartbeats every 5 s
      Sequencing
      Suppression
    Diagnostics
      Versioned policy
      Five rules
      Evidence history
      Finding lifecycle
    Storage
      PostgreSQL 16
      Append-only event log
      Role separation
      Security-barrier views
    API
      FastAPI
      Read and create routes
      One error envelope
      Health checks
    Quality
      Automated tests
      Import boundary checks
      Deterministic replay
      CI on every push
```

## Processing logic

The central idea is a **one-way wall**. The simulator knows the truth; the diagnostic engine
never sees it. It receives only what a vehicle actually reported.

```mermaid
flowchart LR
    subgraph PRIVATE["Private: the simulated truth"]
        CFG["Configuration<br/>and fault schedule"] --> ENG["Simulation engine<br/>state machine"]
    end
    subgraph WALL["Observation boundary"]
        ALLOW["Allowlist<br/>+ validation"] --> SEQ["Sequencer<br/>and delivery"]
    end
    subgraph DIAG["Diagnostics: evidence only"]
        POL[("policy_v1.json<br/>read-only")] --> RULES["Rule engine"]
        RULES --> OUT["Findings, evidence,<br/>next check, uncertainty"]
    end
    ENG -->|report payload| ALLOW
    SEQ -->|delivered snapshots| RULES
    SEQ -. "lost report = gap in sequence" .-> RULES
```

The replay entry point takes exactly three arguments, so there is no side door for the answer:

```python
evaluate(observations, policy, evaluation_sim_ms) -> DiagnosticResult
```

No scenario name, seed, fault timing or hidden state goes in. An extra field is rejected by
validation, and an import test stops the diagnostics package from importing the simulator.

Each finding is decided like this:

```mermaid
flowchart TD
    A["New virtual second"] --> B{"Heartbeat age<br/>15 s or more?"}
    B -- yes --> C["TELEMETRY_STALE<br/>suspend other open findings"]
    B -- no --> D{"Heartbeat overdue?"}
    D -- yes --> E["Hold rule timers<br/>claim nothing new"]
    D -- no --> F{"Rule condition holds<br/>for its full duration?"}
    F -- no --> A
    F -- yes --> G["OPEN finding<br/>with evidence samples"]
    G --> H{"Fresh evidence shows<br/>recovery?"}
    H -- yes --> I["RESOLVED<br/>30 s cooldown"]
    H -- "vehicle fails or cancels" --> J["ENDED_UNRESOLVED"]
    H -- no --> G
```

## What drives it

Nothing reads the wall clock and nothing is random. The whole system is driven by a
**virtual clock**: one tick is exactly 1,000 ms of simulated time. The same configuration
always produces the same reports, findings and events.

```mermaid
sequenceDiagram
    autonumber
    participant R as HeadlessRunner
    participant S as SimulationEngine
    participant O as ObservationSequencer
    participant D as DiagnosticEngine
    loop every virtual second, until the vehicle reaches a terminal state
        R->>S: step()
        S-->>R: transitions + report candidate (on heartbeat or stage change)
        R->>O: register(payload)
        O-->>R: snapshot, or nothing if the delivery was suppressed
        R->>D: evaluate(delivered history, now)
        D-->>R: findings, summary, new events
        R->>R: keep results, then emit
    end
```

Audit timestamps are recorded on the side and are never an input to any calculation.

## Vehicle state machine

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> UPDATE_AVAILABLE
    UPDATE_AVAILABLE --> PRECHECK
    PRECHECK --> CONNECTING
    CONNECTING --> DOWNLOADING
    DOWNLOADING --> TRANSFER_PAUSED: network interrupted
    TRANSFER_PAUSED --> CONNECTING
    DOWNLOADING --> RETRY_WAIT: checkpoint lost
    RETRY_WAIT --> CONNECTING: retry ready
    DOWNLOADING --> VERIFYING: exact package size
    VERIFYING --> READY_TO_INSTALL
    READY_TO_INSTALL --> INSTALLING
    INSTALLING --> POST_INSTALL_CHECK
    POST_INSTALL_CHECK --> COMPLETED
    COMPLETED --> [*]
```

Every active state can also move to `FAILED` (with a named reason) or `CANCELLED`. An edge that
is not allowed raises before anything changes. The full table is in
[docs/state-machine.md](docs/state-machine.md).

## Diagnostic rules

| Code | Opens when | Severity |
|---|---|---|
| `TELEMETRY_STALE` | No accepted heartbeat for 15 s | Medium |
| `DOWNLOAD_STALLED` | Connected, but no new bytes for 120 s | High |
| `NETWORK_THROUGHPUT_LOW` | 30 s average above 0 and below 2 Mbps, sustained 60 s | Medium |
| `PROGRESS_REPORTING_MISMATCH` | Received bytes lead the display by more than 10 points for 30 s | Medium |
| `EXCESSIVE_RETRIES` | More than 5 retries in 10 minutes | Medium |

Every finding carries its evidence, a suggested next check and a statement of what it does
**not** prove. No finding claims a root cause. Thresholds are invented defaults for this
simulator. Details: [docs/diagnostic-policy.md](docs/diagnostic-policy.md).

## Data isolation

The same wall is enforced a second time inside PostgreSQL, by database permissions rather
than by Python filtering.

```mermaid
flowchart TB
    API["FastAPI /api/v1"]
    API -->|"ApplicationPool (ota_app): writes, lab reads"| T
    API -->|"TechnicianPool (ota_technician): technician reads"| V
    subgraph PG["PostgreSQL 16"]
        T[("private · runner · observed")]
        V["technician schema<br/>6 security-barrier views<br/>explicit columns only"]
        T --> V
    end
```

The technician role can read six views and nothing else. A new table is closed to it until
someone grants access. Details: [docs/database.md](docs/database.md).

## How it is built

```mermaid
flowchart LR
    A["Write the requirement"] --> B["State the invariant"]
    B --> C["Implement one small package"]
    C --> D["Test it, including<br/>the ways it can break"]
    D --> E["CI: lint, format,<br/>tests, migrations"]
    E --> F["Record the requirement<br/>to test mapping"]
    F --> A
```

1. **Core first.** State machine, clock, observation boundary and rules are pure Python with no
   database, server or network.
2. **Storage second.** Schema, roles and the append-only event writer were added around the core
   without changing what diagnostics may see.
3. **API third.** Typed read and create routes; technician code can only reach the technician pool.
4. **Proof throughout.** Expected results are worked out from the rules and checked by tests. See
   the [requirement-to-test map](docs/test-matrix.md) and the
   [200-session batch run](docs/batch-run.md).

### Repository map

```text
backend/ota_sim/
  simulation/     private vehicle state, faults, state machine
  observation/    allowlist, sequencing, delivery
  diagnostics/    policy v1 and rule engine
  composition/    headless tick runner and audit journal
  persistence/    two database pools, event writer
  api/            FastAPI routes
  manage.py       bootstrap · migrate · seed
backend/migrations/   Alembic schema
backend/tests/        unit and PostgreSQL integration tests
frontend/             TypeScript type scaffold (no UI yet)
scripts/              checks and the batch runner
docs/                 design notes
```

## Run it

Requires CPython 3.12.13 and uv 0.12.3.

```bash
git clone https://github.com/KIMI-EHU25/ota-diagnostic-simulator.git
```

```bash
cd ota-diagnostic-simulator
```

```bash
uv sync --frozen
```

Engine tests, no database needed:

```bash
./scripts/check-m1.sh
```

Full suite against a temporary PostgreSQL 16 (needs the PostgreSQL 16 tools on `PATH`):

```bash
./scripts/check.sh
```

To run the API, follow the database commands in [docs/database.md](docs/database.md); interactive
documentation is then served at `/docs`. Exact tool versions are in
[docs/toolchain.md](docs/toolchain.md).

## Status

| Area | State |
|---|---|
| Deterministic engine and diagnostic rules | ✅ Done |
| PostgreSQL schema, roles, migration, seed | ✅ Done |
| Read and create HTTP API | ✅ Done |
| Live runner, controls, event stream | ⬜ Not built |
| Technician web dashboard | ⬜ Not built |
| Docker image and demo video | ⬜ Not built |

## Open resources

This project stands on free and open-source software. [OPEN_RESOURCES.md](OPEN_RESOURCES.md)
lists each one, its licence, and what was added or changed on top of it.

## Synthetic data and scope

All vehicles, identifiers, versions, telemetry, schedules and outcomes are synthetic. This is
an independent educational project. It is not a Tesla product and is not affiliated with Tesla.
It does not control any vehicle and uses no real credentials, VINs, APIs or private data.

## Author

**Kimi Hu** · [@KIMI-EHU25](https://github.com/KIMI-EHU25)
