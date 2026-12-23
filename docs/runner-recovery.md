# Runner recovery runbook: backend died, database died

The application runs **one Uvicorn worker and one runner owner**. The owner holds a
session-level PostgreSQL advisory lock on a dedicated autocommit connection. A second
server against the same database retries the lock for 20 s, then exits with a clear
message before any restart recovery can run. Never start two workers; there is no
automatic resume after a loss of ownership.

## What is durable

Every tick is one transaction. Its first statement advances the runner cursor and reserves
the tick's event ids (`runner_states.sim_ms`, `last_event_id`); telemetry, events, state
transitions, changed findings, the checkpoint, the summary and private truth commit with it.
The checkpoint stores only simulator memory (including fractional carry), no RNG use with
the seed, delivery memory and diagnostic rule memory. Accepted reports, findings and
diagnostic events are restored from their own rows. If a commit answer is lost, the task
reads the session back and continues from what actually committed; it never assumes success
or failure.

## Backend died (SIGKILL, crash, lost process)

1. Start exactly one replacement server: `uvicorn ota_sim.api.app:app --host 127.0.0.1 --port ...`.
   Startup takes the advisory lock and runs takeover before readiness can be 200.
2. Takeover raises `runner.runner_ownership.epoch`, locks every `RUNNING` runner row in ID
   order and turns it into `RESTART_PAUSED`, with one `RESTART_PAUSED` event whose
   `reason` is `BACKEND_RESTART` at the same `sim_ms`. No elapsed virtual time is added.
   Manually paused, restart-paused and terminal sessions are not changed.
3. Nothing resumes automatically. Inspect and resume with
   `POST /api/v1/sessions/{id}/resume`. `RUNNING` returns 200 unchanged; paused rows
   become `RUNNING` under the new owner epoch. Start is not a resume: `POST .../start` on
   a paused or terminal session is 409.

Useful read-only checks after takeover:

```sql
SELECT epoch FROM runner.runner_ownership;
SELECT session_id, runner_state, pause_reason, sim_ms, last_event_id, owner_epoch
FROM runner.runner_states ORDER BY session_id;
SELECT session_id, event_id, sim_ms, event_type, payload->>'reason' AS reason
FROM runner.session_events WHERE event_type = 'RESTART_PAUSED' ORDER BY session_id, event_id;
```

For any session, the
runner state's `last_event_id` must equal `max(event_id)`, event ids must be contiguous
from 1, and the checkpoint's `sim_ms` must equal the runner state's. A checkpoint with an
unknown state schema version, another policy hash, or a failed consistency check makes a
resume be accepted and then immediately put the session back into `RESTART_PAUSED` with
reason `STATE_UNREADABLE`.

## Database died (restart, failover, cut connection)

1. The process stays alive. The lock connection notices the loss (checked at least every
   second), takes all session tasks down, disposes the pools and sets readiness to 503.
2. It keeps trying the lock. When PostgreSQL is reachable again it reacquires the lock,
   raises the epoch and performs the same takeover with reason `DATABASE_LOST` at each
   session's last committed `sim_ms`. No automatic resume follows.
3. `GET /api/v1/health/live` remains 200; `GET /api/v1/health/ready` returns 503 until the
   lock, both pools and the Alembic head are usable again.
4. Resume with `POST /api/v1/sessions/{id}/resume` and poll the session until it is
   `FINISHED`. If a tick was committing when the database stopped, the read-back decides
   whether that tick is in the checkpoint; resuming does not replay or duplicate it.

## One session fails while others continue

- A connection whose SQLAlchemy state reports `connection_invalidated` is treated as an
  unusable connection: read back, pause briefly, continue; the lock watcher decides when
  ownership is lost.
- Any other tick error is read back once and the same second is attempted again. If it
  fails again at the same second, only that session becomes `RESTART_PAUSED` with reason
  `SESSION_ERROR`; other sessions continue and the process stays alive.

## Full-check commands

Use only a disposable `_test` database (never port 5432):

```bash
./scripts/check-m1.sh                       # no database
./scripts/check.sh                          # static checks + all tests, including the long process tests
./scripts/test-db.sh uv run --frozen pytest -m runner_process -o addopts=""
```

The normal backend CI job excludes the long process tests; the dedicated
`runner-process` CI job runs them against a disposable PostgreSQL 16.14 service.
