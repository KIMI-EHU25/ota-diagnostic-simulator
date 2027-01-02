# Database, roles and first API

The M2 storage layer is PostgreSQL 16. The engine tests remain in-memory and need no
database; the database and API checks use a disposable PostgreSQL cluster.

## Schema map

```mermaid
erDiagram
    observed_vehicles ||--o{ runner_update_sessions : "vehicle_id"
    observed_diagnostic_policies ||--o{ runner_update_sessions : "policy_hash"
    runner_update_sessions ||--|| runner_runner_states : "session_id"
    runner_update_sessions ||--|| observed_session_summaries : "session_id"
    runner_update_sessions ||--|| private_simulation_configs : "session_id"
    runner_update_sessions ||--o{ runner_session_events : "session_id"
    runner_update_sessions ||--o{ observed_telemetry_samples : "session_id"
    runner_update_sessions ||--o{ observed_findings : "session_id"
    runner_update_sessions ||--|| private_session_checkpoints : "session_id"
    runner_runner_ownership ||--o{ runner_runner_states : "fenced by epoch"
    runner_update_sessions ||--o{ private_state_transitions : "session_id"
    runner_update_sessions ||--|| private_session_truth : "session_id"
    private_scenario_presets ||--o{ private_simulation_configs : "scenario_preset_id"
```

| Schema | Holds | Meaning |
|---|---|---|
| `private` | `scenario_presets`, `simulation_configs`, `session_checkpoints`, `state_transitions`, `session_truth` | True simulator configuration and state. Never readable by `ota_technician`. |
| `runner` | `update_sessions`, `runner_states`, `session_events`, `alembic_version` | Administrative lifecycle, virtual clock and the append-only event log. |
| `observed` | `vehicles`, `diagnostic_policies`, `telemetry_samples`, `findings`, `session_summaries` | Delivered reports and what follows from them. |
| `technician` | six views only | The explicit, security-barrier projection available to the technician role. |

### Tables

- `observed.vehicles`: `id uuid` PK, unique `synthetic_code` (must start `SYN-`), `profile`,
  `last_confirmed_version`, `created_at timestamptz`.
- `observed.diagnostic_policies`: `hash` text PK (sha256), `version`, `canonical_json text`,
  `created_at`.
- `runner.update_sessions`: `id uuid` PK, `vehicle_id` FK, `starting_version`,
  `target_version` (must differ), `policy_hash` FK, `engine_version`, `created_at`; index
  `(created_at DESC, id DESC)` for newest-first lists.
- `runner.runner_states`: `session_id` PK/FK, `runner_state` (CREATED, RUNNING,
  OPERATOR_PAUSED, RESTART_PAUSED, FINISHED, CANCELLED), `pause_reason`, `stop_reason`,
  `speed` text (`1`,`5`,`10`,`30`,`60`,`120`,`instant`), `sim_ms bigint`, `last_event_id`,
  `owner_epoch`, `started_at`, `finished_at`. A check requires `finished_at` exactly for
  FINISHED/CANCELLED. `speed` is the requested speed, changed only by a speed control.
  `pause_reason` is `OPERATOR` for an operator pause and `BACKEND_RESTART`,
  `DATABASE_LOST`, `SESSION_ERROR` or `STATE_UNREADABLE` for a restart pause;
  `stop_reason` is `CANCELLED` after a cancel, `RESOURCE_LIMIT` at a per-session limit and
  otherwise the final stage or failure reason. These administrative fields are private to
  runner code; the controls and limits add no column and no migration.
- `runner.runner_ownership`: one row (`singleton boolean PK DEFAULT true CHECK (singleton)`, `epoch bigint CHECK (epoch >= 0)`), seeded at epoch 0 by migration `0003_runner_recovery`. The runner raises `epoch` when it takes ownership; start/resume read it `FOR SHARE` and write their own epoch into the session. Only `ota_app` SELECT/UPDATE is granted; no INSERT or DELETE.
- `runner.session_events`: PK `(session_id, event_id)`, `event_id > 0`, `sim_ms bigint`,
  `recorded_at timestamptz`, `event_type`, `visibility` (OBSERVED, ADMIN, PRIVATE),
  `schema_version`, `payload jsonb` (must be a JSON object and at most 16,384 bytes as
  text). Append-only; triggers are not used. `recorded_at` is the database's
  `DEFAULT now()`: the UTC wall-clock time at which the writing transaction started. It is
  informational only, not an ordering key. Events in one transaction share it, and a
  wall-clock adjustment can make it earlier than a row written before. Events are ordered
  by `event_id` (contiguous 1..n for an intact log), and `sim_ms` never decreases; a
  reader must not require `recorded_at` to be nondecreasing. Event types cover lifecycle, speed, telemetry,
  transition, diagnosis and resolution (`FINDING_OPENED`, `FINDING_SUSPENDED`,
  `FINDING_RESUMED`, `FINDING_RECOVERED`, `FINDING_ENDED_UNRESOLVED`), restart and an
  unlisted `OWNER_CHANGED` administrative event. The control events carry typed payloads:
  `SESSION_PAUSED` has `reason` (`OPERATOR` for an operator pause), `SESSION_RESUMED` has
  `speed`, `SPEED_CHANGED` has `old_speed` and `new_speed`, `SESSION_CANCELLED` has no
  payload field, and `RESOURCE_LIMIT` has `resource` (`telemetry_samples` or `event_rows`),
  `limit` and `observed_outcome`. A control command appends its lifecycle event in the
  same transaction as the state row; `start` also stores the t = 0 tick's events. A no-op
  appends none; at the event-row budget the same transaction also appends
  `RESOURCE_LIMIT`, and a per-session limit can append it alone. Ticks reserve a
  contiguous event-id range by advancing `last_event_id`; an intact session's event rows
  have ids from 1 to `last_event_id` with no gap, and any other log is treated as
  unreadable.
- `observed.session_summaries`: `session_id` PK/FK, `observed_outcome` (PENDING, COMPLETED,
  FAILED, CANCELLED, UNCONFIRMED), non-negative `duplicate_count`, `late_count`.
  `observed_outcome` comes from delivered reports: a delivered terminal report sets
  COMPLETED, FAILED or CANCELLED, a hidden terminal sets UNCONFIRMED, and a per-session
  limit keeps an already confirmed outcome and otherwise sets UNCONFIRMED. Cancelling the
  runner, pausing and speed changes do not change it.
- `observed.telemetry_samples`: `session_id`, all `ObservedSnapshot` fields except the
  vehicle identity and profile; PK `(session_id, source_sequence)`, index
  `(session_id, source_sim_ms)`. Checks cover retained bytes versus package, percentages
  0–100, non-negative throughput/retries/storage/latency, delivery not before source,
  terminal flag agreeing with stage, and a failure code only for FAILED.
- `observed.findings`: `id uuid` PK, `session_id` FK and the `Finding` fields except
  `policy_version`/`policy_hash`. `occurrence_id` is unique per session; a partial unique
  index on `(session_id, code, scope) WHERE status IN ('OPEN','SUSPENDED')` enforces at most
  one active occurrence. `sample_refs`, `compared_values` and `evidence_history` are jsonb;
  status/resolution, timestamps and serialized arrays/objects are checked.
  A session of an older release keeps its stored entries as they are, also after an update.
  Its open finding gets reports by the present choice (see
  [diagnostic-policy.md](diagnostic-policy.md#the-reports-that-a-finding-names)) with the next
  second that supports it; the entries in its `evidence_history` stay.
- `private.scenario_presets`: `id uuid` PK, unique `(slug, version)`, `title`, `config
  jsonb`; seed inserts five version-1 presets named after the core cases.
- `private.simulation_configs`: `session_id` PK/FK, `scenario_preset_id` FK, `seed bigint`,
  `config jsonb` (a valid `SimulationConfig`), `config_schema_version`.
- `private.session_checkpoints`: one row per session for the later runner; `sim_ms`,
  `last_event_id`, `last_source_sequence`, `state_schema_version` and jsonb `sim_state`,
  `rng_state`, `delivery_state`, `rule_memory`. It is not indexed beyond its PK.
- `private.state_transitions`: PK `(session_id, event_id)`, `sim_ms`, `from_stage`,
  `to_stage`, `reason`.
- `private.session_truth`: PK/FK `session_id`, nullable `internal_outcome`, `failure_reason`,
  `installed_version`. A cancel or a per-session resource limit changes nothing here and
  invents no failure.
- `runner.alembic_version` is Alembic's single head row in `runner`; `ota_app` may SELECT it
  and may not write it.

## Roles and rights

`ota_owner` owns the database, schemas, tables, views and the Alembic table and runs
migrations. The application never uses it. `ota_app` is the application role and can SELECT
the observed, runner and private tables needed for its work, but it cannot DELETE or
TRUNCATE anything.

| Relation group | `ota_app` | `ota_technician` |
|---|---|---|
| `observed` tables | SELECT; INSERT on all except `diagnostic_policies`; UPDATE `vehicles`, `findings`, `session_summaries` | none |
| `runner` tables | SELECT; INSERT on `update_sessions`, `runner_states`, `session_events`; UPDATE `runner_states`, `runner_ownership`; SELECT `alembic_version` only | none |
| `private` tables | SELECT; INSERT all except `scenario_presets`; UPDATE `session_checkpoints`, `session_truth` | none |
| `technician` views | SELECT all six | SELECT all six |
| Schemas | USAGE on observed/runner/private/technician | USAGE on technician only |

`ota_app` has INSERT on exactly 11 non-seed tables and SELECT on all 14 tables, the six
views and `runner.alembic_version`. It has UPDATE only on `observed.vehicles`,
`observed.findings`, `observed.session_summaries`, `runner.runner_states`,
`runner.runner_ownership`, `private.session_checkpoints` and `private.session_truth`. Neither application role has
DELETE, TRUNCATE, REFERENCES, TRIGGER, schema CREATE or database CREATE/TEMP. PUBLIC has no
right in any of these schemas or the public schema; database CONNECT is granted only to the
three `ota_*` roles. No role is a member of another, so `SET ROLE` is refused. Roles are
NOCREATEDB/NOCREATEROLE/NOSUPERUSER/NOBYPASSRLS.

PostgreSQL, not Python, enforces the boundaries: the technician role has no USAGE on the
other schemas and no table privilege; each of the six `technician` views has
`security_barrier=true`, is owned by `ota_owner`, and selects explicit columns. A table
created later in any schema is closed to `ota_technician` without a further migration.
The same holds for functions: migration `0002_function_defaults` revokes the
database-wide default EXECUTE that PUBLIC has on functions (without an `IN SCHEMA`
clause), so a function `ota_owner` creates later in any schema is not executable by
`ota_technician` or `ota_app` until it is granted explicitly.

### Technician views

- `technician.vehicles`: id, synthetic_code, profile, last_confirmed_version, created_at.
- `technician.diagnostic_policies`: hash, version, canonical_json, created_at.
- `technician.sessions`: id, vehicle_id, starting_version, target_version, runner_state,
  pause_reason, speed, sim_ms, last_event_id, observed_outcome, duplicate_count, late_count,
  policy_hash, engine_version, created_at, started_at, finished_at. It deliberately omits
  `stop_reason` and `owner_epoch`, and never joins configuration or truth.
- `technician.telemetry_samples`: the observed snapshot columns plus session/source keys.
- `technician.findings`: the observed finding columns (no private policy fields).
- `technician.session_events`: session_id, event_id, sim_ms, recorded_at, event_type,
  schema_version, payload. It shows OBSERVED rows and only these ADMIN types:
  SESSION_CREATED, SESSION_STARTED, SESSION_PAUSED, SESSION_RESUMED, SPEED_CHANGED,
  RESTART_PAUSED, SESSION_FINISHED, SESSION_CANCELLED, RESOURCE_LIMIT. PRIVATE rows and
  other ADMIN types (for example OWNER_CHANGED) are absent. Event-id gaps are allowed.

The six views are unchanged by the controls and limits: `technician.sessions` still has one
speed column, `speed` (the requested speed), and `pause_reason`, and still omits
`stop_reason` and `owner_epoch`. The API session answer is this row plus two computed
fields, `requested_speed` (equal to `speed`) and `achieved_speed`; neither is a view
column, and `achieved_speed` is not stored anywhere. The full definition is
[the session answer](#the-session-answer).

## Commands and environment

The application reads `OTA_DATABASE_URL` (role `ota_app`) and
`OTA_TECHNICIAN_DATABASE_URL` (role `ota_technician`). `manage` uses
`OTA_BOOTSTRAP_DATABASE_URL` (administrator, database `postgres`) for `bootstrap` and
`OTA_MIGRATION_DATABASE_URL` (role `ota_owner`) for `migrate`/`seed`. All URLs are
`postgresql+asyncpg://role:password@host:port/database`; passwords come only from the
environment and are never printed, stored or included in an error.

`OTA_EVALUATOR_TOKEN` is optional and enables `GET /api/v1/sessions/{id}/ground-truth`.
It must be visible ASCII only: no space, line break, control character or non-ASCII
letter. A malformed token — including bytes that are not UTF-8 — refuses to start; the
startup error names the variable and never the value. An absent or empty token keeps the
ground truth closed: every request answers 403. A successful truth answer carries
`Cache-Control: no-store`.

`OTA_LOG_FILE` is optional and names a file for the server log, at most five files of
10 MiB (see the recovery runbook, "The log file").

```bash
export OTA_BOOTSTRAP_DATABASE_URL=postgresql+asyncpg://postgres:ADMIN_PW@127.0.0.1:PORT/postgres
export OTA_MIGRATION_DATABASE_URL=postgresql+asyncpg://ota_owner:OWNER_PW@127.0.0.1:PORT/ota_dev_test
export OTA_DATABASE_URL=postgresql+asyncpg://ota_app:APP_PW@127.0.0.1:PORT/ota_dev_test
export OTA_TECHNICIAN_DATABASE_URL=postgresql+asyncpg://ota_technician:TECH_PW@127.0.0.1:PORT/ota_dev_test

python -m ota_sim.manage bootstrap   # create the three roles and database if missing
python -m ota_sim.manage migrate     # Alembic head, revision 0005_comparisons
python -m ota_sim.manage seed        # default policy, five presets, SYN-VEH-001 (idempotent)
uvicorn ota_sim.api.app:app          # docs at /docs, routes under /api/v1
```

`bootstrap` is idempotent, creates only the three `ota_*` roles and the target database when
missing, makes `ota_owner` the database owner, and revokes PUBLIC database rights before
granting CONNECT to the three roles. Role passwords come from the URLs and are sent as a
dollar-quoted string literal outside SQLAlchemy's `:parameter` parsing, so every password
PostgreSQL accepts works: quotes, spaces, colons, percent signs, backslashes, dollar
signs, double quotes and non-ASCII letters. `migrate` uses the asynchronous Alembic
environment; the version table is `runner.alembic_version`; `alembic_version` is
readable by `ota_app` but not writable. It applies `0001_initial`, then `0002_function_defaults` (the database-wide default-function revoke
described above), `0003_runner_recovery` (the ownership row and checkpoint/finding
storage), `0004_diagnosis_events` (public event numbers and assessment events) and
`0005_comparisons` (comparison bundles and the comparison view); `0001_initial` is never edited.
An upgrade of a database made by `v0.2.0-beta.1` or earlier must run **stop, `migrate`,
`seed`, start** in that order: the new default policy 1.1.0 row is added by `seed`, not by
`migrate`. Until it is there, readiness and creating a session or a comparison answer 503
`DEFAULT_POLICY_MISSING`; stored sessions stay readable, and `seed` repairs it without a
restart. `seed` is idempotent and preserves existing rows. `seed` inserts the default policy
hash/version/canonical JSON, the five version-1 presets (`healthy`, `actual_stall`,
`stale_display`, `missing_telemetry`, `missing_telemetry_recovery`) with the engine's own
`core_config` JSON, and `SYN-VEH-001`. It uses `ON CONFLICT DO NOTHING` and never updates
existing rows or user sessions; a second or concurrent seed changes nothing, and a
`SYN-VEH-001` a user changed or created is left exactly as it is. Command failures print
one line and exit non-zero: the error kind and SQLSTATE for a database error, a fixed
message naming the setting or role for a local validation error; never a statement, a
bind parameter, a driver message, a password or a URL, and never a traceback. The
application never migrates at startup.

`scripts/test-db.sh <command...>` creates a fresh PostgreSQL 16 cluster under `/tmp` on a
free loopback port (never 5432), exports the four OTA URLs for `ota_integration_test`,
runs the command from the repository root, and always stops and removes the cluster. Tests
refuse a database whose name does not end in `_test` and fail (not skip) when unreachable.
`./scripts/check-m1.sh` runs the no-database suite; `./scripts/check.sh` runs the static
checks and all tests with the disposable database. The long real-process kill/restart and
database-crash tests are marked `runner_process`; `./scripts/check.sh` includes them.
CI runs the non-process backend suite in four disjoint jobs — `backend-unit` (no
database), `backend-integration-1`, `backend-integration-2` and `backend-integration-3`
(PostgreSQL service) — plus `backend-static` for the lockfile, export and Ruff checks.
The `backend-coverage` job checks that the four parts are disjoint and cover the whole
`-m "not runner_process"` collection, then combines their coverage files into one
report for all non-process tests. The dedicated `runner-process` job pins
`ubuntu-24.04` (whose PostgreSQL 16 programs are in `/usr/lib/postgresql/16/bin`), adds
that directory to `PATH`, and uses `scripts/test-db.sh` rather than a service container,
because the crash test must run `pg_ctl` against the same local data directory; it runs all
`runner_process` tests, including the controls recovery tests. The `migration` job runs
the migration/seed sequence twice, and the workflow also runs all frontend checks; the
hosted result is not visible from this environment.

## Runner limits and environment

Five limits are read from the process environment when the application starts; each is a
positive integer, and a malformed value is a startup error that names the variable and
never its value. The defaults are the published product defaults. Tests set small values
through the same variables. `load_settings` puts them in `Settings.limits`; the API passes
that object to the runner supervisor and to `writes.create_session`.

| Variable | Default | `limit` name | Enforced by |
|---|---|---|---|
| `OTA_MAX_SESSIONS` | 1,000 | `stored_sessions` | `POST /api/v1/sessions`, against all `runner.update_sessions` rows |
| `OTA_MAX_LIVE_SESSIONS` | 10 | `live_sessions` | `start` and `resume`, against `runner_states` rows in `RUNNING` |
| `OTA_MAX_BATCH_SESSIONS` | 500 | `batch_sessions` | the one creation function, before any database work; there is no batch route yet |
| `OTA_MAX_TELEMETRY_SAMPLES` | 20,000 | `telemetry_samples` | the tick transaction, against the session's `observed.telemetry_samples` rows |
| `OTA_MAX_EVENT_ROWS` | 100,000 | `event_rows` | the tick transaction, against `runner_states.last_event_id`; the last row is reserved |

`stored_sessions` counts every stored session whatever its state; nothing is deleted
automatically. `live_sessions` counts `RUNNING` rows and is consulted only when `start` or
`resume` would make a session `RUNNING`: a same-state no-op of a `RUNNING` session, or a
request that is 409, does not count or consume a slot. The live count and the transition
are one transaction, so parallel starts cannot both pass the last slot.

A rejected create, start or resume answers 429 `LIMIT_EXCEEDED`; `details` is exactly
`{"limit": <name>, "limit_value": <int>, "current": <int>, "action": <safe sentence>}` and
the message repeats the limit and current count. The action says what the caller can do:
for `live_sessions` it is `Pause or cancel a running session before starting or resuming
another.`, for `stored_sessions` it is `No session is deleted automatically; remove
sessions or raise the configured limit.`, and for `batch_sessions` it is `Split the batch
into at most <limit_value> sessions.` A rejected create stores nothing; a rejected start or
resume leaves the session unchanged. The batch limit is raised as the same
`LimitExceeded` from the one creation function,
`ota_sim.api.writes.create_session(..., limits=Limits(...), batch_size=1)`, before any
database work: a `batch_size` above the limit is refused. `POST /api/v1/sessions` calls it
with the default `batch_size=1`; a future batch route will pass the batch size. The
stored-session count and the insert run under the same creation transaction and advisory
lock. No session is deleted by the application.

The per-session budgets end the session instead of answering 429. Before a tick is
applied, inside its transaction and under the session row lock, the runner checks that the
tick fits: the telemetry sample it would add must not exceed `OTA_MAX_TELEMETRY_SAMPLES`,
and all its events must fit below the reserved row
(`last_event_id + tick_events <= OTA_MAX_EVENT_ROWS - 1`). A tick that would exceed the
telemetry budget, or whose events do not fit below the reserved row, is not executed:
`sim_ms` does not move and no telemetry, event, transition, finding or checkpoint from it
is written. The session then ends with one `RESOURCE_LIMIT` event at the current
`sim_ms`, `runner_state = FINISHED`, `stop_reason = RESOURCE_LIMIT`, `pause_reason = NULL`
and `finished_at` set.

The event-row limit is one rule for every non-cancel event: the last row is reserved for
`RESOURCE_LIMIT`, and a living session may not be left with only that row. A tick, a
command (start, pause, resume or speed), a restart pause or a takeover that fits and
brings `last_event_id` to `OTA_MAX_EVENT_ROWS - 1` while the session is still alive also
writes `RESOURCE_LIMIT` as the last row and sets `FINISHED` in the same transaction. A
command's 200 answer shows the real `FINISHED` state, as does the next read after a
takeover. A tick or start whose own events do not fit below the reserved row is not
executed (a start writes no checkpoint and starts no clock); only `RESOURCE_LIMIT` is
written and the session is `FINISHED`. A tick that fits and brings the log to the
reserved row is executed normally before `RESOURCE_LIMIT` is added. Cancel on an intact
log writes its own `SESSION_CANCELLED` event and never `RESOURCE_LIMIT`. If a changed
limit is lower than the rows already stored, the next non-cancel event attempt ends the
session in the same way without writing its normal event: `RESOURCE_LIMIT` is appended
at the next event number, which can be above the lowered limit, and the session is
`FINISHED`; a no-op command does not trigger this, and cancel still works. A living
session therefore keeps at least two rows free: one for the next non-cancel event and one
reserved for `RESOURCE_LIMIT`.

`RESOURCE_LIMIT` is the only event written by the limit itself: there is no
`SESSION_FINISHED` beside it, no vehicle failure and no truth change. The event payload
names `resource` (`telemetry_samples` or `event_rows`), `limit` and `observed_outcome`.
That outcome is `UNCONFIRMED` unless the session summary already says `COMPLETED`,
`FAILED` or `CANCELLED` (a delivered confirmation is kept); an existing `UNCONFIRMED`
stays. The session is then `FINISHED`: every further command is 409.

## Serializing controls and limits

All control commands and the creation path acquire their locks in one order:

1. `runner.runner_ownership` `FOR SHARE` — commands require the current owner epoch;
   creation takes the row without an epoch check. Takeover is the only writer that locks
   this row `FOR UPDATE`.
2. The `runner.runner_states` row `FOR UPDATE` — one session's commands, ticks and
   takeover serialize here.
3. `pg_advisory_xact_lock(0x4F54415F4C494D49)` — one fixed, transaction-scoped key. Only
   `start`, `resume` and session creation take it, after their row locks. It makes the
   count of `RUNNING` rows (or of all stored sessions) and the write that changes the
   count one transaction: parallel requests cannot both pass a limit.

`pause`, `cancel` and the speed change take steps 1 and 2 only. A tick takes the session
row `FOR UPDATE` only (never the ownership row and never the advisory lock); it reads the
telemetry count and `last_event_id` under that row lock, and rejects a runtime whose
stored speed, owner epoch or `sim_ms` does not match the row. The conditional update that
reserves the tick's event ids repeats the stored-speed predicate. Takeover locks the
ownership row `FOR UPDATE`, raises the epoch and then locks the `RUNNING` session rows in
ID order; it does not take the advisory lock. A pause, cancel or speed command that opens
while a takeover holds the ownership row waits on its `FOR SHARE`; after the takeover
commits it reads the raised epoch and answers 503 without changing the session (beyond
the takeover's own restart pause).

This order cannot deadlock. The advisory lock is one fixed key, not per session, and is
always taken last, by commands that already hold their session row. A session row is never
held while waiting for ownership. A takeover holds ownership before touching any session
row, so a command can never wait for ownership while holding a session row. A tick holds
one session row and waits for no other lock. Creation holds ownership `FOR SHARE` and the
advisory lock, then inserts without locking an existing session row. Hence no lock holder
can wait for a lock held by a waiter in a cycle.

A command is bounded. Each command runs under a per-session asyncio lock and a 5 s command
timeout (`COMMAND_TIMEOUT_SECONDS`); the API answers within 10 s even when all ten
application connections are in use. The lock entry is held weakly: it exists only while a
command holds or waits for it, so unknown session ids and ended sessions leave no lock
entry, and a lock somebody waits for is never removed. A timeout, a lost ownership (the
process is no longer
ready or the ownership row names another epoch), a connection-layer failure, or a
SQLAlchemy connection error while the command runs is 503 `DATABASE_UNAVAILABLE` with a
safe message. Nothing is changed by a command that did not commit, and retrying is safe: a repeat of a committed
state change is a no-op 200 and a repeated start or resume does not create a second task.

## API boundary

Two SQLAlchemy async pools live in one process: `ApplicationPool` (10 connections, no
overflow) for writes, runner ticks and the Lab `/scenarios` reads, and `TechnicianPool`
(3 connections, no overflow) for technician reads. A separate one-connection autocommit
engine holds the ownership advisory lock. Pool connections set
`client_connection_check_interval`; the lock connection also uses short TCP keepalives.
Ownership checks are serialized and their SQL is shielded from the caller, so a command
timeout or a cancelled readiness check cannot cancel it and close the lock connection;
a real connection failure is still reported and noticed by the watcher within a second.
`bootstrap` sets `idle_in_transaction_session_timeout` to 10 s for `ota_app` and 30 s for
`ota_technician`. The technician read module
imports only `TechnicianPool`; a test proves by import and type that it cannot reach the
application pool. POST and PATCH responses are re-read through the technician views after
commit, so a write response can never return more than a GET. Every error has exactly
`{code, message, request_id, details}`; malformed input, unknown references and bad
cursors are 422, missing resources
404, duplicate vehicle codes and runner state conflicts are 409, database unavailability
503 `DATABASE_UNAVAILABLE`, an incorrect Alembic revision 503 `SCHEMA_MISMATCH`, a missing
default policy 503 `DEFAULT_POLICY_MISSING` (readiness and the routes that create sessions), and
internal failures 500 `INTERNAL_ERROR`. A runner conflict is 409 `CONFLICT` with `state`,
`allowed` and `allowed_commands` in `details`; a stored-session or live-session limit is
429 `LIMIT_EXCEEDED` with `limit`, `limit_value`, `current` and `action`; a lost ownership,
command timeout or connection-layer failure is 503 `DATABASE_UNAVAILABLE`. Error text
contains no submitted value, SQL, driver message, URL or stack trace; logs contain only
exception type, request id and path. Readiness checks both pools, the Alembic head and the
default policy, and recovers without restart.

A 503 from one of the five control commands says "The result could not be confirmed; the
change may have been stored. Repeating the command is safe." — also where it is certain
that nothing was stored — because the command may have committed before its answer was
lost. Every other route keeps "The database is unavailable."

Every HTTP route, including routes without a body and the docs/OpenAPI routes, accepts at
most **65,536 bytes (64 KiB)** of request content. A declared `Content-Length` above that
is refused before the body is read; otherwise received bytes are counted while reading and
reading stops at the first byte over the limit, so a missing or too-small declaration does
not hide an oversized body. The answer is 413 `PAYLOAD_TOO_LARGE` in the usual envelope,
with `details: {"limit": 65536}` and a message naming the 65536-byte limit; body content is
neither echoed nor logged. A body at the limit is replayed to the route unchanged.
Compressed bodies are not unpacked: a gzip body is rejected as malformed JSON (422), and
`Content-Encoding` alone is ignored. OpenAPI
documents 408 and 413 on every API route, 429 on create/start/resume, and a 409 at the five
commands as the session-state conflict (not a duplicate resource).

The complete body must arrive within **10 s from the start of the request**, on every
route and across all its parts: a byte at a time or an endless chunked body does not
extend the deadline. After it the request answers 408 `REQUEST_TIMEOUT` in the usual
envelope with `Connection: close`; the route never runs, so a command has not begun and
nothing is stored. A body that completes within 10 s is processed normally. SIGTERM ends the server within 15 s even with such a request open.

If a request announces a body (`Transfer-Encoding`, or `Content-Length` above 0) and the
connection ends before its last part, the route never runs: a body-less command is not
carried out and nothing is stored, whether the client closes, resets, closes only the
write side, ends a chunked body early, or sends a broken chunk (the server's own 400
stays). A request that announces no body is complete with its headers; a complete body is
still ignored by the commands, including one that is not JSON.

### A committed create whose response cannot be read

`POST /api/v1/sessions` writes its six rows through the application pool and then reads
the response back through the technician view. The app transaction commits before that
read. If the technician pool or the view read fails after the commit, the request answers
`503 DATABASE_UNAVAILABLE`, `503 SCHEMA_MISMATCH` (a missing grant) or `500
INTERNAL_ERROR` (an unreadable row) although the session exists, is complete and is
returned by a later `GET /api/v1/sessions/{id}`. The same window exists for `POST
/api/v1/vehicles`, which also answers with a technician-view read.

The write is not rolled back, and the API has no idempotency key: posting the same body
again creates a second session. A client that receives a 503 or 500 from a create
request (or a transport error after sending it) should therefore look at the list first —
`GET /api/v1/sessions`, newest first (`created_at DESC, id DESC`) — and only try again
when its session is not in the list. `GET /api/v1/vehicles` serves the same purpose
after a vehicle create.

Looking once is not enough when the answer was lost: the request can still be waiting, and the
server goes on with it after the client is gone. Both create routes therefore end as a whole within
`COMMAND_TIMEOUT_SECONDS` (5 s), which covers the wait for a connection of the pool, every
statement and the read of the answer. After that they answer `503 DATABASE_UNAVAILABLE`, and
nothing is stored later. A commit that was under way at that moment can have happened; its row is then visible
at once. So a client that finds nothing ten seconds after it lost the answer can send again. The lab
does that (`SETTLE_MS` in `frontend/src/lab/make.ts`), and `test_environment.py` holds the two numbers
apart. Reads that are answered meanwhile prove nothing: they use other connections.


### A committed command whose answer cannot be read

A control command commits before its session answer is read back through the technician
view. All five command routes wrap the command and that read in one answer deadline,
`COMMAND_ANSWER_TIMEOUT_SECONDS` (9 s); the transaction itself keeps its 5 s
`COMMAND_TIMEOUT_SECONDS`. If all three technician connections are in use, the change can
commit and the request answers `503 DATABASE_UNAVAILABLE` at the answer deadline. The
message says the result could not be confirmed, the change may have been stored and
repeating the command is safe. The stored change remains. Retrying the same command is
safe: it is now the unchanged/no-op
200 answer and starts no second task (start/resume), while the stored pause, cancel or
speed is already in effect. A command that cannot obtain an application connection is
stopped by its 5 s transaction timeout before committing and also answers 503.

Cancellation of a session task and of the technician read is bounded: the command waits
only a short grace after cancelling its old task (`TASK_CLEANUP_GRACE_SECONDS`), and the
read is awaited in its own task only until the answer deadline. Whatever is still
unwinding — the old runner task (even one whose tick is waiting on PostgreSQL), a
stuck read — is reaped by **one background cleanup task per session**; its exception is consumed, no second runner task is made while it
runs, the periodic sweep gives a running session its one task once it is gone, and
`stop()` waits for the cleanup. A frozen PostgreSQL therefore still gets a 503 within
9 s from the request start, and a retry after it thaws is a 200 no-op.

### Runner controls and recovery

The control routes are `POST /api/v1/sessions/{id}/start`, `/pause`, `/resume` and
`/cancel`, and `PATCH /api/v1/sessions/{id}/speed` with a body such as `{"speed": 30}`.
Each returns 200 with the session answer. The full state table, the no-op rule and the
event list are in [architecture.md](architecture.md#controls-speed-and-limits). In brief,
every command locks the ownership row `FOR SHARE`, then the session row `FOR UPDATE`,
changes the runner row and appends its lifecycle event in one transaction, and answers
after that commit; start also stores the t = 0 report, events and checkpoint there.
Normally one control event is written; at the event-row budget the transaction may write
`RESOURCE_LIMIT` instead of, or after, the control event, finish the session and return
the real `FINISHED` state. A lost command answer is safe to retry: a repeated no-op does
not add an event or a second task. A command that does not fit the state is 409
`CONFLICT` with
details `{"state": "<RunnerStatus>", "allowed": [...], "allowed_commands": [...]}`. The
two lists are the same and use the command names `start`, `pause`, `resume`, `cancel` and
`speed` allowed in the current state: `FINISHED` allows none, `CANCELLED` allows only
`cancel`, `CREATED` allows `start`, `cancel` and `speed`, `RUNNING` allows all five, and
either paused state allows `pause`, `resume`, `cancel` and `speed`. The message names the
state and the allowed commands and nothing about the simulation. An unsupported speed is
422 in every state. A start or resume rejected by the live limit is 429; a start or resume
that is accepted never creates a second task or event when it is retried.

A session whose event cursor does not fit its log answers 409 for a speed change, and for
pause while it is `RUNNING`, with only `cancel` allowed. Start on a `CREATED` row whose
event cursor does not fit its log answers 409 naming state `CREATED` with only `cancel`
allowed. A `CREATED` row whose configuration is unreadable cannot start either: that 409
names state `CREATED` with `cancel` and `speed` allowed (the stored speed can still be
changed). Cancel still works on such a log without writing an event. A session whose checkpoint has an unknown schema
version, another policy hash or a failed consistency read is put back into
`RESTART_PAUSED` with reason `STATE_UNREADABLE`; a repeated non-connection failure at one
virtual second becomes `RESTART_PAUSED` with reason `SESSION_ERROR`. See
[runner-recovery.md](runner-recovery.md) before operating a restart or a database outage.

### The session answer

`SessionOut` is the `technician.sessions` row plus `requested_speed` and `achieved_speed`.
`speed` is kept and equals `requested_speed`, the stored `runner_states.speed`.
`achieved_speed` is a float or `null`: simulated seconds per real second over the last
10 s of **real time** ending now (or at the latest sample if that is later), rounded to
three decimals, measured by the current owner's in-memory speed meter. The latest sample
credits at most one expected tick interval (`1/speed`, zero at `instant`) of simulated
progress; waiting for the next tick therefore does not lower the rate (no flicker at 1x),
while a longer stall does: with 5 s without a committed tick at 60x the answer is about
30. After a whole 10 s window without a committed tick it is **`0.0`**, not `null` and
not the last number: we looked and nothing moved. It is `null` for every state that is
not running (`CREATED`, operator- or restart-paused, `FINISHED`, failed or `CANCELLED`),
before at least 10 s of running samples exist, immediately after a resume or a speed
change (the window resets), and after a restart or lost ownership until the new owner
has measured 10 s. It is
not stored and is not a view column. The list and
single-session reads and every command response use this same answer: the response is
read back through the technician view after the write commits and then enriched with the
two speed fields. `stop_reason` and `owner_epoch` stay private: they are absent from
`technician.sessions` and from every session answer, list item and POST/PATCH response.

A pause or cancel is a runner action and writes no vehicle stage, transition, telemetry or
failure. A pause that is not ended by the event budget sets `pause_reason` to `OPERATOR`;
cancel sets `stop_reason` to `CANCELLED` and `finished_at`, clears `pause_reason`, and
does not touch `observed_outcome`. That
outcome stays what delivered reports left it: `PENDING` with no delivered terminal report,
`UNCONFIRMED` after a hidden terminal, and `COMPLETED`, `FAILED` or `CANCELLED` only from
a delivered terminal report. A cancel never writes `FAILED` and changes no truth, vehicle
or telemetry row. A speed change normally writes one `SPEED_CHANGED` event and is used by
the next tick; at the event-row budget it ends the session as described above instead.
The same speed is a no-op 200. After cancel there is no further tick and the installed
version stays. There is no SSE endpoint yet.


## Diagnostic policy rows and the present assessment

`seed` writes both packaged policy rows: 1.0.0 and the default 1.1.0. A new session gets
the default policy hash and engine version 0.2.0; begin, resume and load of a stored
session read that session's own `observed.diagnostic_policies` row, verify its canonical
text against the stored hash and use that policy, never the newest one. An old session
with 1.0.0 therefore keeps its old text and hash. The engine computes the present
assessment, fixed-order checks and suspended finding ids from the rules of that second;
they are part of the engine result and the recording, not a new database column or table
in this step. The low-rate pattern start is part of the diagnostic checkpoint memory
(version 2); a version 1 checkpoint has no such field and is converted once by rebuilding
the start from its stored reports.


## Public event numbering and assessment storage (0004)

Migration 0004 keeps `runner.session_events.event_id` internal and adds
`public_id` (BIGINT, nullable for private events) plus `runner.runner_states.last_public_id`.
A BEFORE INSERT trigger assigns the next public number from the session row lock;
the writer never sets it. `runner.is_public_event(event_type, visibility)` is the
single allowlist and `runner.public_payload` filters a public payload to its listed
fields; STAGE_CHANGED and OWNER_CHANGED are never public. A partial unique index on
`(session_id, public_id)` and CHECKs bound `last_public_id` to the highest public
number and the public count. Existing rows are backfilled by internal order; the
technician views expose the public number, the session's public cursor, and the
vehicle code/profile. ASSESSMENT_CHANGED joins the event vocabulary and is written
only when the stored assessment body changes. Migration 0005 can be taken back:
its downgrade drops the comparison view and both comparison tables, returning to 0004.
Migration 0004 cannot be taken back because public numbers are the stable reference;
the way back past it is a backup.


## Comparison bundles (0005)

`runner.comparisons` holds one idempotency key (unique), request hash and barrier second;
`runner.comparison_sessions` binds exactly three positions to three sessions, each
session in at most one bundle. `technician.comparison_sessions` exposes only the
comparison id, position, session id, barrier second and created time; no case or label.
The app role may select and insert these rows; the technician sees only the view.
The bundle is written in one transaction with the idempotency lookup, the three
sessions, vehicles and presets; a failure leaves nothing.
