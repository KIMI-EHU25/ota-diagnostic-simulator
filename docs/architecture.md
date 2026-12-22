# Architecture and isolation boundaries

Milestone M1 is a pure Python core. It deliberately stops before the database, API and
browser layers so that timing, state and diagnostic semantics can be tested independently.

## Package direction

```mermaid
flowchart LR
    C[Composition / headless runner]
    S[simulation<br/>private state]
    O[observation<br/>allowlist and delivery]
    D[diagnostics<br/>policy and rule engine]
    P[(policy_v1.json<br/>read-only)]
    C --> S
    C --> O
    C --> D
    S -->|ObservationPayload at report boundaries| O
    O -->|ObservedSnapshot only| D
    P --> D
```

| Package | Owns | May import | Must not import |
|---|---|---|---|
| `ota_sim.simulation` | Private vehicle state, fault schedule, seed usage, state machine, work/counters | Own package, `observation.contracts` value types | `diagnostics`, database or web packages |
| `ota_sim.observation` | Strict payload schema, sequencing, heartbeat delivery, suppression | Own package | `simulation`, `diagnostics`, persistence or web packages |
| `ota_sim.diagnostics` | Versioned thresholds, evidence/finding lifecycle, summary values | Own package, `observation.contracts` | `simulation`, `composition`, database or web packages |
| `ota_sim.composition` | Joining the three sides, headless tick runner, separate audit journal | All three domain packages | Nothing in this milestone |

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

The database/API runner layer will make the third category concrete in a later milestone.
No such table or endpoint exists yet.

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
