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
  FINISHED/CANCELLED. These administrative fields are private to runner code.
- `runner.runner_ownership`: one row (`singleton boolean PK DEFAULT true CHECK (singleton)`, `epoch bigint CHECK (epoch >= 0)`), seeded at epoch 0 by migration `0003_runner_recovery`. The runner raises `epoch` when it takes ownership; start/resume read it `FOR SHARE` and write their own epoch into the session. Only `ota_app` SELECT/UPDATE is granted; no INSERT or DELETE.
- `runner.session_events`: PK `(session_id, event_id)`, `event_id > 0`, `sim_ms bigint`,
  `recorded_at timestamptz`, `event_type`, `visibility` (OBSERVED, ADMIN, PRIVATE),
  `schema_version`, `payload jsonb` (must be a JSON object and at most 16,384 bytes as
  text). Append-only; triggers are not used. Event types cover lifecycle, speed, telemetry,
  transition, diagnosis and resolution (`FINDING_OPENED`, `FINDING_SUSPENDED`,
  `FINDING_RESUMED`, `FINDING_RECOVERED`, `FINDING_ENDED_UNRESOLVED`), restart and an
  unlisted `OWNER_CHANGED` administrative event.
- `observed.session_summaries`: `session_id` PK/FK, `observed_outcome` (PENDING, COMPLETED,
  FAILED, CANCELLED, UNCONFIRMED), non-negative `duplicate_count`, `late_count`.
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
  `installed_version`.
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

## Commands and environment

The application reads `OTA_DATABASE_URL` (role `ota_app`) and
`OTA_TECHNICIAN_DATABASE_URL` (role `ota_technician`). `manage` uses
`OTA_BOOTSTRAP_DATABASE_URL` (administrator, database `postgres`) for `bootstrap` and
`OTA_MIGRATION_DATABASE_URL` (role `ota_owner`) for `migrate`/`seed`. All URLs are
`postgresql+asyncpg://role:password@host:port/database`; passwords come only from the
environment and are never printed, stored or included in an error.

```bash
export OTA_BOOTSTRAP_DATABASE_URL=postgresql+asyncpg://postgres:ADMIN_PW@127.0.0.1:PORT/postgres
export OTA_MIGRATION_DATABASE_URL=postgresql+asyncpg://ota_owner:OWNER_PW@127.0.0.1:PORT/ota_dev_test
export OTA_DATABASE_URL=postgresql+asyncpg://ota_app:APP_PW@127.0.0.1:PORT/ota_dev_test
export OTA_TECHNICIAN_DATABASE_URL=postgresql+asyncpg://ota_technician:TECH_PW@127.0.0.1:PORT/ota_dev_test

python -m ota_sim.manage bootstrap   # create the three roles and database if missing
python -m ota_sim.manage migrate     # Alembic head, revision 0003_runner_recovery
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
described above) and `0003_runner_recovery` (the ownership row and checkpoint/finding
storage); `0001_initial` is never edited. `seed` inserts the default policy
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
database-crash tests are marked `runner_process`; `./scripts/check.sh` includes them, while
the normal CI backend job excludes them with `-m "not runner_process"`. The dedicated
`runner-process` job pins `ubuntu-24.04` (whose PostgreSQL 16 programs are in
`/usr/lib/postgresql/16/bin`), adds that directory to `PATH`, and uses
`scripts/test-db.sh` rather than a service container, because the crash test must run
`pg_ctl` against the same local data directory. The GitHub Actions workflow also runs the
migration/seed sequence twice and all frontend checks; the hosted result is not visible
from this environment.

## API boundary

Two SQLAlchemy async pools live in one process: `ApplicationPool` (10 connections, no
overflow) for writes, runner ticks and the Lab `/scenarios` reads, and `TechnicianPool`
(3 connections, no overflow) for technician reads. A separate one-connection autocommit
engine holds the ownership advisory lock. Pool connections set
`client_connection_check_interval`; the lock connection also uses short TCP keepalives.
`bootstrap` sets `idle_in_transaction_session_timeout` to 10 s for `ota_app` and 30 s for
`ota_technician`. The technician read module
imports only `TechnicianPool`; a test proves by import and type that it cannot reach the
application pool. POST responses are re-read through the technician views after commit, so a
POST can never return more than a GET. Every error has exactly `{code, message, request_id,
details}`; malformed input, unknown references and bad cursors are 422, missing resources
404, duplicate vehicle codes 409, database unavailability 503 `DATABASE_UNAVAILABLE`, an
incorrect Alembic revision 503 `SCHEMA_MISMATCH`, and internal failures 500
`INTERNAL_ERROR`. Error text contains no submitted value, SQL, driver message, URL or stack
trace; logs contain only exception type, request id and path. Readiness checks both pools
and the Alembic head and recovers without restart.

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


### Runner start, resume and recovery

`POST /api/v1/sessions/{id}/start` starts a `CREATED` session exactly once and returns 200;
a `RUNNING` session is returned unchanged, while paused and terminal sessions are 409.
`POST /api/v1/sessions/{id}/resume` accepts either paused state and returns 200, returns a
`RUNNING` session unchanged, and is 409 for `CREATED` or terminal sessions. Both read the
ownership row `FOR SHARE` and refuse an epoch that is not the current owner's. A lost
start/resume answer is safe to retry: a RUNNING session with this owner's epoch and no
task gets one; retries do not add a second event or task. Start/resume end the
transaction before their response is read through the technician view, and the response
never contains owner epoch, stop reason, checkpoint or truth.

There is no pause, cancel, speed-change or SSE endpoint yet. The speed chosen at creation
is the only speed used. A session whose checkpoint has an unknown schema version, another
policy hash or a failed consistency read is put back into `RESTART_PAUSED` with reason
`STATE_UNREADABLE`; a repeated non-connection failure at one virtual second becomes
`RESTART_PAUSED` with reason `SESSION_ERROR`. See [runner-recovery.md](runner-recovery.md)
before operating a restart or a database outage.
