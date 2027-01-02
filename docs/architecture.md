# Architecture and isolation boundaries

Milestone M1 is a pure Python core whose timing, state and diagnostic semantics are tested
independently of any service. M2 adds PostgreSQL storage, the role-separated technician
boundary, migration/seed commands and the first read/create API. It also includes a
durable runner: one owner, atomic checkpoints at every virtual second, start, pause,
resume and cancel, speed changes, resource limits and crash recovery. A recorded
comparison page replays committed engine output and does not call the API. SSE, the
Docker image, other pages and diagnostics/telemetry read endpoints are still later work.
The page's folders, data flow and live-adapter seam are documented in
[docs/frontend.md](frontend.md); the runner recovery procedure is in
[docs/runner-recovery.md](runner-recovery.md).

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
| `ota_sim.runner` | Durable ownership, lifecycle and control transactions, limits, injectable clock and achieved-speed meter | The three domain packages, persistence, SQLAlchemy | API route modules |
| `ota_sim.persistence` | Database settings, two distinct async pools, typed event payloads and the single append-only event writer | SQLAlchemy, asyncpg, domain contracts/config value types | API route modules or simulator engines |
| `ota_sim.api` | Typed FastAPI read/create routes, validation, pagination, error envelope, readiness | persistence, domain contracts/config, FastAPI | running the simulator or diagnostics engine; technician read code imports only `TechnicianPool` |
| `ota_sim.server_log` | The operator lines on the terminal and the optional log file of limited size (`OTA_LOG_FILE`) | Standard library only | Everything else |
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
The durable runner's tick waiting and achieved-speed meter use an injectable monotonic
clock; that value is administrative and never enters the simulation or diagnostics.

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
back. Creating a session starts no runner task: only start, resume and the other controls
do that. A full stored-session count answers 429 and writes nothing. The technician read
functions also reject an `ApplicationPool` at runtime, not only in their type hints.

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
checkpoint in the same transaction; at the event-row budget it ends as `FINISHED` with
`RESOURCE_LIMIT` instead (below). `start`, `pause`, `resume`, `cancel` and the speed
change follow the state table under [Controls, speed and limits](#controls-speed-and-limits);
`resume` moves either paused state back to `RUNNING` without advancing virtual time.

A dedicated autocommit connection holds one PostgreSQL advisory lock and a one-row
`runner.runner_ownership.epoch` fences every control command and every tick. A second process
retries for 20 s and exits before takeover; it never changes a session. On acquiring
ownership the runner raises the epoch and turns every `RUNNING` session into
`RESTART_PAUSED`, with one event and a reason (`BACKEND_RESTART` after a process restart,
`DATABASE_LOST` after losing the lock, `SESSION_ERROR`, or `STATE_UNREADABLE`). A
`RUNNING` session at the event-row budget ends as `FINISHED` with `RESOURCE_LIMIT` in the
same transaction instead. Other sessions are untouched. There is no automatic resume.

The frequent ownership check is cancellation-safe: its SQL is serialized and runs in a
task shielded from the command or request that is waiting, so a command reaching its
time limit (or a cancelled `/health/ready` check) never cancels the call or closes the
lock connection; the advisory lock stays held and other sessions keep running. A real
connection failure still returns a failed check, and the watcher notices it within a
second, stops the tasks and takes over as above.

Each tick computes its next state in memory, counts its events, then starts its transaction
by locking the session row `FOR UPDATE` and checking the per-session limits. It rejects a
runtime whose stored owner epoch, `sim_ms` or speed no longer matches the locked row (for
example a runtime loaded before a `SPEED_CHANGED` committed). Unless a limit ends the
session, it makes a conditional update of the runner row (`session_id`, `owner_epoch`,
previous `sim_ms`, `RUNNING`, `speed`) that adds the tick's event count to `last_event_id`.
The returned high-water mark is the only source of event ids. Telemetry,
events, transitions, changed findings, checkpoint, summary and truth commit atomically.
The checkpoint's simulator memory includes every `SimulationState` field, fractional carry,
deterministic RNG record (no random draw, the seed), delivery state and diagnostic rule
memory. Accepted reports, findings and diagnostic events are restored from their rows; no
report payload is copied into the checkpoint. `DiagnosticEngine.restore` replays the
engine's own late/repeated-report acceptance rule. The engine attribute guard tests name
every attribute and its source.

After any error, including cancellation or a lost COMMIT answer, the task discards its
memory copy and reads the runner row with `FOR UPDATE` before the other reads. If the tick
committed, the next step starts from the new checkpoint; if not, the same second is retried
once and then paused with `SESSION_ERROR`. A broken connection is different: it is followed
by a read-back and a short pause while the lock watcher decides whether ownership is lost.
The database and runner-state pools and the lock connection are described in
[docs/database.md](database.md); the operator procedure is in
[docs/runner-recovery.md](runner-recovery.md).

## Controls, speed and limits

Controls are runner actions and never vehicle actions. `POST
/api/v1/sessions/{id}/start`, `/pause`, `/resume` and `/cancel`, and `PATCH
/api/v1/sessions/{id}/speed` with a body such as `{"speed": 30}`, take effect between two
ticks. Every command locks the ownership row `FOR SHARE`, then the session row `FOR
UPDATE`, and answers after its transaction commits. A no-op answer is 200 and changes
nothing: no event, no new value and no second task. A command that does not fit the state
answers 409 `CONFLICT`; its details carry the current `state`, the `allowed` commands and
the same list as `allowed_commands`, and say nothing about the simulation. An unsupported
speed is 422 in every state. A backend that has lost ownership answers 503
`DATABASE_UNAVAILABLE` and changes nothing. Commands wait within a fixed limit, including
for a pool connection: with all ten application connections in use they answer within
10 s, with 503 if the work could not be done, and a retry is safe.

| State | `start` | `pause` | `resume` | `cancel` | speed, other value |
|---|---|---|---|---|---|
| `CREATED` | `RUNNING` | 409 | 409 | `CANCELLED` | 200, stored |
| `RUNNING` | 200, unchanged | `OPERATOR_PAUSED` | 200, unchanged | `CANCELLED` | 200, next tick |
| `OPERATOR_PAUSED` | 409 | 200, unchanged | `RUNNING` | `CANCELLED` | 200, stored |
| `RESTART_PAUSED` | 409 | 200, unchanged | `RUNNING` | `CANCELLED` | 200, stored |
| `FINISHED` | 409 | 409 | 409 | 409 | 409 |
| `CANCELLED` | 409 | 409 | 409 | 200, unchanged | 409 |

The table gives the normal state transitions; the event-row budget can end a session in
the same transaction that would otherwise change it (below). A change normally writes
exactly one lifecycle event: `SESSION_STARTED`, `SESSION_PAUSED`, `SESSION_RESUMED`,
`SESSION_CANCELLED` or `SPEED_CHANGED` (old speed, new speed and `sim_ms`).
`recorded_at` is the UTC transaction-start wall time written by the database; it is not
an ordering key (events in one transaction share it, and a wall-clock adjustment can
move it backwards). Event order is `event_id`, and `sim_ms` does not decrease. These are
ADMIN events: `technician.session_events` shows them, hides
PRIVATE rows and hidden ADMIN kinds such as `OWNER_CHANGED`, and its payload is the typed
one. A pause that does not end at the event budget sets `pause_reason` to `OPERATOR` and
changes no OTA stage,
writes no transition and no telemetry and creates no vehicle failure. A cancel writes no
vehicle state either: no further tick runs and the installed version stays. It does not
change the observed outcome: that comes from delivered reports only, so without a final
report a cancelled run is not a failure. `CANCELLED` as an observed outcome only says that
a delivered report reported that stage. A session whose event numbers do not fit its log
can still be cancelled: it becomes `CANCELLED`, one safe line goes to the server log and
no event is written into the damaged log. A speed change on such a session is 409 with
`cancel` as the only allowed command, and a `RUNNING` row refuses pause the same way; a
session already paused stays unchanged on pause, and resume answers 200 and leaves it
`RESTART_PAUSED` with reason `STATE_UNREADABLE`. On the next owner, a run paused by an
operator stays `OPERATOR_PAUSED`; only `RUNNING` rows are taken over.

Speed sets the interval between tick deadlines and nothing else. The allowed speeds are
1, 5, 10, 30, 60, 120 and `instant`. At speed s the next tick is due one interval (1/s
seconds) after the previous tick was due. If work or a slow machine has already passed
that moment, the tick runs at once and the schedule continues from now; normal work time
is absorbed, a slow phase is never caught up, and ticks are never skipped, joined or
repeated. If the machine is too slow, the clock is slower. `instant` is only a speed:
pause, cancel and speed changes work there as at any other speed, including with ten
sessions at `instant`. The same seed and configuration give the same observed times,
counters, findings and outcome at every allowed speed; only the real-time schedule
differs. Real waiting is administrative and is never an input to diagnostics, so it
cannot create a finding. The session answer carries both speeds: `speed` (kept for
compatibility), `requested_speed` (equal to it; the `runner_states.speed` column) and
`achieved_speed`, the simulated seconds per real second over the last 10 s of **real
time** ending now (or at the latest committed sample if later). The latest sample credits
at most one expected tick interval of simulated progress, so waiting for the next tick
does not lower a 1x rate (no flicker), while a longer stall does: 5 s without a tick at
60x reports about 30, and once a whole 10 s window has passed without a committed tick
the answer is `0.0` — not `null` and not the last number: we looked and nothing moved.
`achieved_speed` is a number once at least 10 s of running data exist in the current
window. It is `null` before that, in every state that is not running (created,
operator- or restart-paused, finished, failed or cancelled), immediately after a resume
or speed change, and while this process has lost ownership or after a restart until the
new owner has measured 10 s. Waiting and measurement use an injectable monotonic clock
(`ota_sim.runner.clock.Clock`; `SystemClock` in production), so tests move time without
real waiting. Pausing freezes sampling, timers, retry deadlines and report age: a real
pause of any length changes no result.

Limits are configured by the process settings and checked inside the transaction that
creates or changes the session, so parallel requests cannot pass one together. A rejected
request answers 429 `LIMIT_EXCEEDED` with `limit`, `limit_value`, `current` and a safe
`action` in its details, and stores or changes nothing.

| Limit | Default | Effect |
|---|---|---|
| Stored sessions | 1,000 | `POST /sessions` answers 429; nothing is deleted automatically |
| Live sessions (`RUNNING`) | 10 | `start` and `resume` answer 429 and the state is unchanged |
| Sessions per batch | 500 | checked in the one session-creation function before any database work; there is no batch route yet |
| Telemetry samples per session | 20,000 | a tick that would exceed the budget is not executed |
| Event rows per session | 100,000, the last reserved | a tick runs only if its events fit before the reserved row; a tick or command that fills the log ends the session in the same transaction |

At either per-session limit the runner writes one `RESOURCE_LIMIT` event, sets `FINISHED`
with `stop_reason = RESOURCE_LIMIT` and stops. The telemetry limit is enforced before a
tick: the tick that would store a sample beyond the budget is not executed. For events
the last row is reserved. A tick runs only if all its events fit up to the row before the
last; a tick that does not fit is not executed and only `RESOURCE_LIMIT` is written. If a
tick or a command that fits brings the log up to that row while the session is still
alive, the same transaction also writes `RESOURCE_LIMIT` as the last row and finishes the
session; the command's 200 answer shows the real `FINISHED` state. A living session
therefore has at least two rows free: one for the next command or restart pause and one
reserved for `RESOURCE_LIMIT`. This is one rule for every non-cancel event. Cancel on an
intact log writes its own event and never `RESOURCE_LIMIT`. If a changed limit is lower
than the rows already stored, the next non-cancel event attempt ends the session in the
same way without writing its normal event; a no-op command does not trigger it, and
cancel still works. There is no `SESSION_FINISHED` beside `RESOURCE_LIMIT`, no vehicle
failure and no truth change. The observed outcome becomes
`UNCONFIRMED` unless a delivered report has already confirmed `COMPLETED`, `FAILED` or
`CANCELLED`; an existing `UNCONFIRMED` stays `UNCONFIRMED`. `stop_reason` is private: it
is not in `technician.sessions` or in any session answer. The lock sequence that makes
counting and creation one transaction, the environment overrides and why it cannot
deadlock with a tick or a takeover are in
[docs/database.md](database.md#serializing-controls-and-limits); the operator view is in
[docs/runner-recovery.md](runner-recovery.md).

The HTTP boundary accepts at most 65,536 bytes (64 KiB) of request content on every
route, including routes without a body and the docs/OpenAPI routes. `Content-Length` is
checked first; without it (or with a smaller declaration) bytes are counted while reading
and reading stops at the first byte over. Oversized requests get 413
`PAYLOAD_TOO_LARGE` with `details: {"limit": 65536}` in the usual error envelope, naming
the limit, with no body content echoed or logged. Compressed bodies are not unpacked: a
gzip body is rejected as malformed JSON (422), and `Content-Encoding` alone is ignored.
The complete body must arrive within **10 s from the start of the request** on every
route; a byte at a time or an endless chunked body does not extend that deadline. After
it the request answers 408 `REQUEST_TIMEOUT` in the usual envelope with
`Connection: close`; the route never runs (a command has not begun and nothing is
stored). OpenAPI documents 408 wherever it documents 413, and SIGTERM ends the server
within 15 s even with such a request open. A body that completes within the 10 s is processed normally.
When a request announces a body (`Transfer-Encoding`, or `Content-Length` above 0) and the
connection ends before its last part, the route does not run: the command is not carried
out and nothing is stored. No answer of ours is needed; a broken chunk keeps the 400 the
server itself sends. A request that announces no body is complete with its headers, and a
complete body is still ignored by the commands that take none.

A control command and its post-commit technician read share one 9 s answer deadline
(`COMMAND_ANSWER_TIMEOUT_SECONDS`); its transaction keeps the 5 s
`COMMAND_TIMEOUT_SECONDS`. Cancelling a session task or the technician read is bounded
by a short grace and the rest of the unwind continues in **one background cleanup task
per session**, so a database that stops answering cannot hold the HTTP answer, even while a tick of
the same session is already waiting on PostgreSQL; the periodic sweep later gives a running session its one task again, and `stop()` waits for
that cleanup. If the change committed but the answer cannot be read, the request
answers 503 `DATABASE_UNAVAILABLE` with "The result could not be confirmed; the change
may have been stored. Repeating the command is safe."; the change stands and a retry
is a safe no-op 200. Other routes keep the plain "The database is unavailable." text.

## Version numbers

Six numbers describe different things and do not have to be equal.

| Number | Value | Changes when |
|---|---|---|
| Release of the repository | `v0.2.0-beta.2` | a state is published |
| Python distribution, frontend package | `0.2.0b2`, `0.2.0-beta.2` | with each release |
| Diagnostic engine (`ENGINE_VERSION`) | `0.2.0` | equal reports could lead to another conclusion |
| Diagnostic policy | `1.1.0` for new sessions; stored sessions keep `1.0.0` | a rule or a threshold changes |
| Recording format | `ota-recording/2` | the structure of the recorded files changes |
| Database schema | `0005_comparisons` | a migration is added |

Sessions and recordings store the engine version to say which rules judged them. Storing and
restoring the state for recovery changed no conclusion, so the engine keeps its number. The
recording format changed to `ota-recording/2` when the present assessment, checks, check
reasons and suspended ids were added; both recorded parts are regenerated and checked byte
for byte. New sessions use policy 1.1.0; a stored session keeps its own policy row by hash.


## Present assessment and policy versions

The diagnostic engine returns the present `assessment` (ABNORMAL, NORMAL_SUPPORTED,
OBSERVING, UNKNOWN) beside the unchanged summary, with the fixed-order `checks` (the five
rules, then FINAL_REPORT or COVERAGE) and `suspended` finding ids. It uses what the rules
calculated in this second; the remembered window starts (including the low-rate pattern
start) are rule state, restored from the diagnostic checkpoint and kept independent of the
age of a session. `assessment` is calculated and used on the recorded page; its body is
also stored as the payload of `ASSESSMENT_CHANGED` when it changes, and the runtime
restores the last one after a restart. New sessions use policy 1.1.0, with the new stall
wording and the VERIFICATION_FAILED finding for a delivered FAILED report; a stored
session keeps its own policy row by hash. The summary, findings, thresholds and rule
events are unchanged.


## Public event numbers and technician history

A technician sees a short gapless public number in `event_id` for every event they
may see, while the internal `event_id` stays the storage, recovery and audit key.
`runner.session_events.public_id` is written once by a BEFORE INSERT trigger from
`runner.runner_states.last_public_id` under the writer's row lock; a partial unique
index and CHECKs keep `last_public_id` equal to the highest public number and to the
count. `runner.is_public_event(event_type, visibility)` is the only allowlist (it
never admits STAGE_CHANGED or OWNER_CHANGED); `runner.public_payload` passes only the
listed payload fields. `technician.session_events` shows the public number as
`event_id` and `technician.sessions` exposes `last_public_id` as `last_event_id`,
plus `synthetic_code`, `vehicle_profile`; every session answer carries
`event_numbering: "public-1"`. No technician answer, header or log carries an
internal event number. Existing rows are backfilled in internal order by migration
0004; downgrade is not supported (restore a backup).

New technician reads (all read through the technician pool and are checked by the
published contract models before sending): `GET /api/v1/sessions/{id}/diagnostics`
(one repeatable-read moment: session, present assessment, findings, readings,
evidence, policy); `GET .../events` (public numbered pages with a bound cursor);
`GET .../telemetry` (delivered reports as JSON pages or a UTF-8 CSV export);
`GET .../stream` (SSE: `session_event`, `state`, `clock`, `keepalive`, `resync`,
`end`; shared reader per session, at most ten state messages a second, 200-event
pages, bounded cursor and `Last-Event-ID`/`after`, 32 open streams per process, 10 s
slow-reader timeout, 204 at an exhausted cursor, stream ends on a refused state).
A page is read only after the one before has left the program, so at most 200 events wait
for one client, however long the session is. A client that takes nothing for 10 s loses
its connection and its place; it returns with the number of its last event and gets every
later event once and in order.
`ASSESSMENT_CHANGED` is written in the tick transaction only when the assessment
body differs from the last stored one, after finding events and before the terminal
event; never by a command or a restart pause. It counts in the event-row limit. A
stored session keeps its own policy row by hash; a version 1 diagnostic checkpoint
is converted in its own form and resumes (a damaged one is refused).


## The overview of all sessions

`GET /api/v1/overview` counts all stored sessions in one repeatable-read moment of the
technician's role; it reads the technician views only and is never cached. Every session is in
exactly one of seven groups: cancelled; not over (created, running, paused); and after the end
completed, failed or unconfirmed, by what the vehicle reported. The shares are of completed
plus failed, with one decimal place, and `null` when there is none of both. Durations are
virtual time from the first report of the download to the final report, of completed sessions
only: the median, and the 95th percentile by nearest rank. When the report before the first one
of the download was not delivered, nobody knows when the download began; the session is counted
in `left_out` and has no duration. `open_findings` has the numbers by severity and names at most
20, the most severe first, then the newest session; `total` is always the whole number. Their
`detected_sim_ms` counts from the start of the simulation, not of the download, so the overview page
does not show it. `recent` has the ten newest sessions in the order of `GET /api/v1/sessions`.
An answer whose parts do not fit each other is refused with 500.


## Comparison, the three-session bundle, reports and ground truth

`GET /api/v1/sessions/compare` (two or three distinct session ids, request order kept)
returns the compared sessions in one repeatable-read moment, their common barrier when
they belong to one bundle and notices for different virtual times or missing starts.
`POST /api/v1/comparisons/50` needs `Idempotency-Key`; in one transaction it creates
three unlabelled sessions from the three presets (actual stall, stale display, missing
telemetry; seed 42), three vehicles and one comparison at barrier 640000 ms. A replay of
the same key and body answers the first result with `Idempotency-Replayed: true`; another
body is 409; fewer than three free stored places is 429 and stores nothing. Every
bundle session stops once at its barrier second with an operator pause reason `BARRIER`;
a resume continues from the same second and never stops there again. `GET .../report`
returns the hashed report JSON or one escaped self-contained HTML page, built from
public events and stored reports and independently checked against storage. The
`content_sha256` is the SHA-256 hex digest of the UTF-8 JSON of `content` with sorted
keys, separators `,` and `:` and no escaping of non-ASCII characters
(`ensure_ascii=False`). `GET .../telemetry?format=csv` is the whole delivered history as
UTF-8 CSV with formula
and control-character guards; `GET .../ground-truth` requires the evaluator token
(constant-time comparison, 403 first, 404/409/200, absent or empty `OTA_EVALUATOR_TOKEN`
always 403; visible ASCII only, a malformed token refuses to start) and is the one answer
that may carry private fields; it is sent with `Cache-Control: no-store`. Migration 0005
adds `runner.comparisons`,
`runner.comparison_sessions` and the read-only `technician.comparison_sessions` view.


## The ten-second connection abort on SIGTERM

On SIGTERM (and SIGINT) open streams end at once, and a timer armed by the same
signal aborts every HTTP connection still open ten seconds later. This covers a
large report or any other answer whose bytes are still queued in a socket after its
route returned and whose client does not read. The normal graceful shutdown then
finishes and running sessions are handled as at every other normal end. A client
that reads slowly but finishes within the ten seconds receives its complete answer.
