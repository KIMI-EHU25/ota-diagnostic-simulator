# Architecture and isolation boundaries

Milestone M1 is a pure Python core whose timing, state and diagnostic semantics are tested
independently of any service. M2 adds PostgreSQL storage, the role-separated technician
boundary, migration/seed commands and the first read/create API. It also includes a
durable runner: one owner, atomic checkpoints at every virtual second, start/resume and
crash recovery. A recorded comparison page replays committed engine output and does not
call the API. Pause, cancel, speed changes, limits, SSE, the Docker image, other pages and
diagnostics/telemetry read endpoints are still later work. The page's folders, data
flow and live-adapter seam are documented in [docs/frontend.md](frontend.md); the runner
recovery procedure is in [docs/runner-recovery.md](runner-recovery.md).

## Package direction

```mermaid
flowchart LR
    C[Composition / headless runner]
    S[simulation<br/>private state]
    O[observation<br/>allowlist and delivery]
    D[diagnostics<br/>policy and rule engine]
    P[(policy_v1.json<br/>read-only)]
    A[api<br/>FastAPI /api/v1]
    R[persistence<br/>two pools + event writer]
    DB[(PostgreSQL<br/>private · runner · observed)]
    V[(technician views<br/>security barrier)]
    C --> S
    C --> O
    C --> D
    S -->|ObservationPayload at report boundaries| O
    O -->|ObservedSnapshot only| D
    P --> D
    A --> R
    A -->|schemas, config validation| D
    R --> DB
    R --> V
    A -->|reads via TechnicianPool only| V
    A -->|writes and Lab reads via ApplicationPool| DB
```

| Package | Owns | May import | Must not import |
|---|---|---|---|
| `ota_sim.simulation` | Private vehicle state, fault schedule, seed usage, state machine, work/counters | Own package, `observation.contracts` value types | `diagnostics`, database or web packages |
| `ota_sim.observation` | Strict payload schema, sequencing, heartbeat delivery, suppression | Own package | `simulation`, `diagnostics`, persistence or web packages |
| `ota_sim.diagnostics` | Versioned thresholds, evidence/finding lifecycle, summary values | Own package, `observation.contracts` | `simulation`, `composition`, database or web packages |
| `ota_sim.composition` | Joining the three sides, headless tick runner, separate audit journal | All three domain packages | Database or web packages |
| `ota_sim.persistence` | Database settings, two distinct async pools, typed event payloads and the single append-only event writer | SQLAlchemy, asyncpg, domain contracts/config value types | API route modules or simulator engines |
| `ota_sim.api` | Typed FastAPI read/create routes, validation, pagination, error envelope, readiness | persistence, domain contracts/config, FastAPI | running the simulator or diagnostics engine; technician read code imports only `TechnicianPool` |
| `ota_sim.manage` | `bootstrap`, `migrate`, `seed` commands only | Alembic, SQLAlchemy, seed sources | API route code |

`backend/tests/test_boundaries.py` scans every diagnostics module with an AST import test
for forbidden simulator, composition, database and web imports, and calls the diagnostics
module in a clean subprocess that never loads those modules. That focused test does not
claim to enforce import direction for the other packages.

## Three kinds of state

1. **Private simulator state** — `SimulationConfig`, `Faults`, `SimulationState` and
   `SimulationEngine`. It holds actual retained/transferred bytes, the fault schedule, seed,
   private stage progression and internal failure reasons. It is not an input to diagnostics.
2. **Observed data** — `ObservationPayload` and the delivered `ObservedSnapshot`. The latter
   is the complete, strict, technician-visible vehicle report after admission, sequencing
   and timestamps. Diagnostics accepts only this type.
3. **Administrative/audit state** — runner lifecycle, simulated clock, playback speed and
   UTC audit records. These are outside the deterministic vehicle and diagnostic inputs in
   M1. `AuditJournal` gives them their own per-session sequence and timezone-aware UTC time;
   neither is read by the simulation or diagnostic calculations.

The M2 storage layer makes the third category concrete: `runner` holds update sessions,
runner states and the typed append-only event log; `observed` holds delivered telemetry,
findings and session summaries; `private` holds scenario presets, simulation configuration,
checkpoints, private transitions and truth; `technician` is a six-view, explicit-column,
security-barrier projection. The role split is enforced by PostgreSQL, not a Python filter.
`docs/database.md` has the schema map, exact rights and commands.

## Diagnostic input contract

```python
evaluate(
    observations: Sequence[ObservedSnapshot],
    policy: DiagnosticPolicy,
    evaluation_sim_ms: int,
) -> DiagnosticResult
```

Those are the three and only parameters of the replay entry point. `DiagnosticEngine`
takes a policy in its constructor, then accepts the same observed history and evaluation
time. It is not given a session object, scenario name, seed, fault schedule, expected
outcome, database session, repository, or handle to the simulator. Extra fields fail
Pydantic validation because the observation and evidence models use `extra="forbid"`.

`ObservedSnapshot` carries:

- synthetic vehicle identifier and profile;
- per-session source sequence, source time, delivered time, heartbeat flag and terminal flag;
- reported stage, retained bytes, package bytes, owner-displayed progress and throughput;
- connected flag, cumulative retries, storage, latency, reported/target version, and a
  failure code only for a reported terminal failure.

It has no field for scenario identity, seed, injected fault timing, hidden stage or
simulator truth. `retained_progress_pct` is reconstructed from delivered bytes; it is not
the owner-facing number.

## Trust boundaries and visible non-truth

- `ObservationPayload` is the allowlist at the vehicle-report boundary. Any missing or
  unexpected field, non-finite number, out-of-range percentage, or bytes value above the
  package is rejected. Numeric fields have explicit finite upper bounds, and identifiers
  use the same bounded character rule in `SimulationConfig`. This is tested with injected
  fault/scenario/event metadata and with oversized values.
- `ObservedSnapshot` additionally requires delivery not earlier than its source timestamp,
  and requires the terminal flag to agree with the reported stage.
- `HeadlessResult` is a **review/test object** containing private state, ground truth-like
  configuration, and diagnostics. It is not the technician view and must not be serialized
  into a technician endpoint in a later milestone. Composition will then build separate lab
  and technician DTOs.
- M1 makes no browser or network claims. The engineer's inspection log is a test tool, not
  evidence of a UI.

## Determinism

There is no wall-clock read and no random draw in the simulation or diagnostic path.
`seed` is carried in `SimulationConfig` so it can be persisted and compared, and the M1
fixtures make no stochastic selection. The values are deterministic for every run. Wall
time enters only through the optional `AuditJournal` clock and never flows back into a tick.

The headless runner's `max_ticks` is a composition limit independent of the vehicle
watchdog. Reaching it stops the batch loop without fabricating a vehicle failure; the
private state remains non-terminal and the observed outcome remains `PENDING`.

## M2 application boundary

`ota_sim.persistence` builds two unrelated pool types from two environment URLs:
`ApplicationPool` (role `ota_app`) for every write and the Lab `/scenarios` reads, and
`TechnicianPool` (role `ota_technician`) for responses containing only technician-visible
fields. `ota_sim.api.technician_reads` imports and accepts only `TechnicianPool`; an import
and type test proves it cannot reach the application pool. `ota_app` has no DELETE or
TRUNCATE and UPDATE on only the mutable tables listed in [docs/database.md](database.md);
`ota_technician` has SELECT on the six
views and nothing else. A table created later is closed to the technician role without a
further grant.

A POST is a technician response after a write: the write commits through the application
pool, then the same technician read function used by GET reads the row through the
technician view. A POST therefore cannot return a property a GET does not. Creating a
session is one transaction across `runner.update_sessions`, `runner.runner_states`,
`observed.session_summaries`, `private.simulation_configs`, `private.session_truth` and
event 1 (`SESSION_CREATED`, ADMIN, via the typed event writer); any failure rolls all of it
back. Nothing starts a runner in this milestone. The technician read functions also reject
an `ApplicationPool` at runtime, not only in their type hints.

`0002_function_defaults` is a separate migration; `0001_initial` is never edited. It revokes
the database-wide default EXECUTE that PUBLIC holds on functions created by `ota_owner`,
without an `IN SCHEMA` clause, so a function added later in any schema cannot be executed
by `ota_technician` or `ota_app` until it is granted explicitly. A private-capable event
type (`STAGE_CHANGED`, `OWNER_CHANGED`) has no default visibility; a call that omits it is
refused before anything is stored. `manage` failures print only an error kind and SQLSTATE,
never a statement, parameter, driver message, URL or password.

All routes are under `/api/v1`, with `/docs` and `/openapi.json` served by FastAPI. Errors
use exactly `{code, message, request_id, details}` and never echo submitted values, SQL,
driver messages, a URL or a stack trace. `/health/live` does not touch the database;
`/health/ready` checks both pools and the Alembic head and recovers without a restart.
See [docs/database.md](database.md) for the schema, rights matrix and commands.


## Durable runner, ownership and recovery

`ota_sim.runner` owns the administrative lifecycle, virtual clock, playback speed and owner
epoch as a typed `RunnerState`, separate from `SimulationState` (private) and
`ObservedSnapshot` (delivered). It starts no work at session creation. `POST
/sessions/{id}/start` moves `CREATED` to `RUNNING` and stores the t = 0 report, events and
checkpoint in the same transaction; `POST /sessions/{id}/resume` moves either paused state
back to `RUNNING` without advancing virtual time.

A dedicated autocommit connection holds one PostgreSQL advisory lock and a one-row
`runner.runner_ownership.epoch` fences every start, resume and tick. A second process
retries for 20 s and exits before takeover; it never changes a session. On acquiring
ownership the runner raises the epoch and turns every `RUNNING` session into
`RESTART_PAUSED`, with one event and a reason (`BACKEND_RESTART` after a process restart,
`DATABASE_LOST` after losing the lock, `SESSION_ERROR`, or `STATE_UNREADABLE`). Other
sessions are untouched. There is no automatic resume.

Each tick computes its next state in memory, counts its events, then starts its transaction
with a conditional update of the runner row (`session_id`, `owner_epoch`, previous
`sim_ms`, `RUNNING`) that adds that count to `last_event_id`. The returned high-water mark
is the only source of event ids. Telemetry, events, transitions, changed findings,
checkpoint, summary and truth commit atomically. The checkpoint's simulator memory includes
every `SimulationState` field, fractional carry, deterministic RNG record (no random draw,
the seed), delivery state and diagnostic rule memory. Accepted reports, findings and
diagnostic events are restored from their rows; no report payload is copied into the
checkpoint. `DiagnosticEngine.restore` replays the engine's own late/repeated-report
acceptance rule. The engine attribute guard tests name every attribute and its source.

After any error, including cancellation or a lost COMMIT answer, the task discards its
memory copy and reads the runner row with `FOR UPDATE` before the other reads. If the tick
committed, the next step starts from the new checkpoint; if not, the same second is retried
once and then paused with `SESSION_ERROR`. A broken connection is different: it is followed
by a read-back and a short pause while the lock watcher decides whether ownership is lost.
The database and runner-state pools and the lock connection are described in
[docs/database.md](database.md); the operator procedure is in
[docs/runner-recovery.md](runner-recovery.md).

## Version numbers

Six numbers describe different things and do not have to be equal.

| Number | Value | Changes when |
|---|---|---|
| Release of the repository | `v0.2.0-beta.1` | a state is published |
| Python distribution, frontend package | `0.2.0b1`, `0.2.0-beta.1` | with each release |
| Diagnostic engine (`ENGINE_VERSION`) | `0.1.0` | equal reports could lead to another conclusion |
| Diagnostic policy | `1.0.0` | a rule or a threshold changes |
| Recording format | `ota-recording/1` | the structure of the recorded files changes |
| Database schema | `0003_runner_recovery` | a migration is added |

Sessions and recordings store the engine version to say which rules judged them. Storing and
restoring the state for recovery changed no conclusion: the batch run and the recording are
byte for byte the same as before. So the engine keeps its number and the recording stays valid.
