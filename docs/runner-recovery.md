# Runner recovery runbook: backend died, database died

The application runs **one Uvicorn worker and one runner owner**. The owner holds a
session-level PostgreSQL advisory lock on a dedicated autocommit connection. A second
server against the same database retries the lock for 20 s, then exits with a clear
message before any restart recovery can run. Never start two workers; there is no
automatic resume after a loss of ownership. Operator controls — pause, resume, cancel and
speed — are durable transactions; each answers after its commit and is safe to retry.

## What is durable

Every tick is one transaction. Under the session row lock it checks the per-session
telemetry and event-row budgets, then advances the runner cursor and reserves the tick's
event ids (`runner_states.sim_ms`, `last_event_id`); telemetry, events, state transitions,
changed findings, the checkpoint, the summary and private truth commit with it. The
checkpoint stores only simulator memory (including fractional carry), no RNG use with the
seed, delivery memory and diagnostic rule memory. Accepted reports, findings and diagnostic
events are restored from their own rows. If a commit answer is lost, the task reads the
session back and continues from what actually committed; it never assumes success or
failure.

A control command is one transaction too: it locks the ownership row `FOR SHARE` and the
session row `FOR UPDATE`, changes the runner row and appends its lifecycle event
(`SESSION_STARTED`, `SESSION_PAUSED`, `SESSION_RESUMED`, `SESSION_CANCELLED` or
`SPEED_CHANGED`), then answers. Normally exactly one lifecycle event is written; `start`
also stores the t = 0 report, events and checkpoint. At the event-row budget the same
transaction also writes `RESOURCE_LIMIT`. A no-op appends nothing. A client that loses an
answer can repeat its request: a repeat of a committed change is a no-op 200. Pause and
cancel take effect between two ticks and never cut a tick. Pause does not advance
`sim_ms`, so sampling, timers, retry deadlines and report age stand still; a real pause of
any length changes no result. See [Limits](#limits) for how the event-row budget can also
end a session in the same transaction.

## Operator controls

The state table in [architecture.md](architecture.md#controls-speed-and-limits) is the
rule. The routes, with `BASE=http://127.0.0.1:8000/api/v1` and a session `$ID`, are:

```bash
curl -sS -X POST "$BASE/sessions/$ID/pause"
curl -sS -X POST "$BASE/sessions/$ID/resume"
curl -sS -X POST "$BASE/sessions/$ID/cancel"
curl -sS -X PATCH "$BASE/sessions/$ID/speed" \
  -H 'content-type: application/json' -d '{"speed": 30}'
```

A successful command is 200 with the session answer, which shows `runner_state`, `speed`
and its alias `requested_speed`, and `achieved_speed`. `start` on `RUNNING`, `resume` on
`RUNNING`, `pause` on either paused state and `cancel` on `CANCELLED` are 200 no-ops, and
so is the same speed. Any other state combination is 409 `CONFLICT`; `details` names the
current `state` and the allowed commands in `allowed` and `allowed_commands`, and the
message says what is allowed. An unsupported speed (anything outside 1, 5, 10, 30, 60,
120 and `instant`) is 422 in every state. A 429 `LIMIT_EXCEEDED` from `start` or `resume`
means the live-session limit is full: pause or cancel a running session, or raise
`OTA_MAX_LIVE_SESSIONS` and restart the backend, then retry. A 503
`DATABASE_UNAVAILABLE` means the process lost ownership, or a command could not finish in
time; nothing was changed if it did not commit, and retrying is safe.

What to expect:

- **Pause** changes `RUNNING` to `OPERATOR_PAUSED` with `pause_reason=OPERATOR` and one
  `SESSION_PAUSED` event. It touches no vehicle stage, transition, telemetry or finding.
  `sim_ms` stops. A speed change on a paused session is stored immediately and used when
  it resumes.
- **Cancel** changes a non-terminal session to `CANCELLED` with `stop_reason=CANCELLED`,
  clears `pause_reason` and writes one `SESSION_CANCELLED` event. No further tick runs and
  the installed version stays. The cancel does not change `observed_outcome`: only a
  delivered report can make it `COMPLETED`, `FAILED` or `CANCELLED`, otherwise it stays
  `PENDING` or `UNCONFIRMED`. A cancelled runner is not a vehicle failure. A repeated
  cancel is 200 unchanged; `FINISHED` is 409.
- **Speed** sets the tick interval only: the next tick is due one interval after the
  previous tick was due, and if that moment has already passed it runs at once with the
  schedule continuing from now. Normal work time is absorbed and a slow machine never
  causes catch-up; `achieved_speed` is a measurement, so ten sessions at 120x can show
  less than 120. After a resume or a speed change `achieved_speed` is `null` for the
  first 10 s of running data. It is also `null` while paused, for a finished or cancelled
  session, and after a restart or lost ownership. `speed` / `requested_speed` always
  shows the stored request. `instant` is only a speed: pause, cancel and speed changes
  work there as at any other speed, including with ten sessions at `instant`. A stall
  shows in the measurement: 5 s without a committed tick at 60x reports about 30; after a
  whole 10 s window without a tick it is `0.0`, not `null`: we looked and nothing moved.
- **A per-session limit** ends the session as `FINISHED` with the private
  `stop_reason=RESOURCE_LIMIT` and one `RESOURCE_LIMIT` event. A tick that would exceed
  the telemetry budget is not executed. For events, the last row is reserved: a tick runs
  only if its events fit before it, and a tick or command that fills the log to that
  point ends the session in the same transaction; a command's 200 answer then shows
  `FINISHED`. There
  is no `SESSION_FINISHED`, no vehicle failure and no truth change; the observed outcome
  is `UNCONFIRMED` unless already confirmed. The session cannot be resumed; inspect the
  event, raise the limit if appropriate, and create a new session for further work.

## Backend died (SIGKILL, crash, lost process)

1. Start exactly one replacement server: `uvicorn ota_sim.api.app:app --host 127.0.0.1 --port ...`.
   Startup takes the advisory lock and runs takeover before readiness can be 200.
2. Takeover raises `runner.runner_ownership.epoch`, locks every `RUNNING` runner row in ID
   order and turns it into `RESTART_PAUSED`, with one `RESTART_PAUSED` event whose
   `reason` is `BACKEND_RESTART` at the same `sim_ms`. No elapsed virtual time is added.
   Manually paused, restart-paused and terminal sessions are not changed. A session paused
   by an operator stays `OPERATOR_PAUSED` with `pause_reason=OPERATOR`; `CANCELLED` and
   `FINISHED` stay as they are. The stored speed and `pause_reason` survive the restart.
   A `RUNNING` session whose event log is at the event-row budget ends as `FINISHED` with
   `RESOURCE_LIMIT` in the same transaction instead of `RESTART_PAUSED` (the reserved
   limit event is written and the `paused` log line carries `reason=RESOURCE_LIMIT`).
3. Nothing resumes automatically. Inspect and resume with
   `POST /api/v1/sessions/{id}/resume`. `RUNNING` returns 200 unchanged; paused rows
   become `RUNNING` under the new owner epoch. Start is not a resume: `POST .../start` on
   a paused or terminal session is 409. After ownership returns, `achieved_speed` is
   `null` until the new owner has 10 s of running data; resuming also resets that window.

Useful read-only checks after takeover:

```sql
SELECT epoch FROM runner.runner_ownership;
SELECT session_id, runner_state, pause_reason, stop_reason, speed, sim_ms, last_event_id, owner_epoch
FROM runner.runner_states ORDER BY session_id;
SELECT session_id, event_id, sim_ms, event_type, payload->>'reason' AS reason
FROM runner.session_events WHERE event_type = 'RESTART_PAUSED' ORDER BY session_id, event_id;
SELECT session_id, event_id, sim_ms, event_type, recorded_at, payload
FROM runner.session_events ORDER BY session_id, event_id;
```

For any session, the
runner state's `last_event_id` must equal `max(event_id)`, event ids must be contiguous
from 1, and the checkpoint's `sim_ms` must equal the runner state's. A checkpoint with an
unknown state schema version, another policy hash, or a failed consistency check makes a
resume be accepted and then immediately put the session back into `RESTART_PAUSED` with
reason `STATE_UNREADABLE`.

The ownership check is cancellation-safe: its SQL is serialized and runs shielded from
the command or request waiting for it. A command reaching its 5 s limit (for example
while another command still holds the session row) or a cancelled `/health/ready` check
therefore does not cancel the check or close the lock connection; the advisory lock
stays held and the other sessions keep running. Only a real connection failure makes
the check fail, and the watcher notices that within a second.

## Upgrading an older database

Stop the server, run `migrate`, then `seed`, then start the server. A database made by
`v0.2.0-beta.1` gets migration 0004/0005 plus the new default policy 1.1.0 row from
`seed`; between `migrate` and `seed`, readiness and creating a session answer 503
`DEFAULT_POLICY_MISSING`. `seed` is idempotent and leaves existing rows as they are. `0004` refuses
to downgrade (public numbers are a stable reference); `0005` can be downgraded to 0004,
dropping the comparison view and tables.

## Database died (restart, failover, cut connection)

1. The process stays alive. The lock connection notices the loss (checked at least every
   second), takes all session tasks down, disposes the pools and sets readiness to 503.
2. It keeps trying the lock. When PostgreSQL is reachable again it reacquires the lock,
   raises the epoch and performs the same takeover with reason `DATABASE_LOST` at each
   session's last committed `sim_ms`. No automatic resume follows.
3. `GET /api/v1/health/live` remains 200; `GET /api/v1/health/ready` returns 503 until the
   lock, both pools and the Alembic head are usable again. While ownership is lost, every
   control command answers 503 `DATABASE_UNAVAILABLE` and changes nothing.
4. Resume with `POST /api/v1/sessions/{id}/resume` and poll the session until it is
   `FINISHED`. If a tick was committing when the database stopped, the read-back decides
   whether that tick is in the checkpoint; resuming does not replay or duplicate it.

## Controls across a crash and a busy pool

- A restart does not undo a control that committed. A speed change stays in effect and is
  present in the next tick's conditional reservation; an operator pause stays
  `OPERATOR_PAUSED`; a cancel stays `CANCELLED` and no tick runs after it. A control that
  did not commit did not happen. After the new owner is ready, repeat the request: a
  repeat of a committed change is a 200 no-op, and the state table is the same for the
  retry. A retry of `pause` that finds the session `RESTART_PAUSED` returns 200 unchanged
  and does not turn it into an operator pause; use `resume` to start it again. A retry of
  `start` on a session taken over as `RESTART_PAUSED` is 409; `resume` is the command to
  use.
- A paused session has no task on either owner. Resuming starts one task from the stored
  checkpoint and the same `sim_ms`; the stored speed is used and the achieved-speed window
  starts empty. No virtual time is added for the pause or the outage, and a resume never
  catches up.
- When all ten application pool connections are held, a command waits at most its 5 s
  command timeout and answers within 10 s: if it did not get a connection it is 503
  `DATABASE_UNAVAILABLE` and changes nothing. It does not wait for a running task. No
  task and no pool connection is lost, and a retry after the pool is free is safe.
- When all three technician connections are held, a command can already have committed
  when its answer cannot be read. The whole command, including that read, is bounded by
  the 9 s answer deadline; it answers `503 DATABASE_UNAVAILABLE` within 10 s with a
  message saying the result could not be confirmed, the change may have been stored and
  repeating the command is safe. The change stands; repeating the command is a 200 no-op
  (start/resume creates no second task).
- When the database itself stops answering, a command still answers within 9 s: the
  old session task's cancellation (also when its tick is already waiting on
  PostgreSQL) and a stuck technician read continue in one background cleanup task per
  session. Whatever they still have to clean up finishes there without
  holding the answer; the task's exception is consumed, no second runner task is made,
  the periodic sweep gives a RUNNING session its one task again afterwards, and `stop()`
  waits for that cleanup. A retry after the database thaws is a 200 no-op with the
  stored state.
- An incomplete request body — none, a byte at a time, or chunked without an end — has
  at most 10 s from the start of the request on every route. After that the answer is
  408 `REQUEST_TIMEOUT` with `Connection: close`; the command has not begun and nothing
  is stored. A body that completes within 10 s is processed normally. SIGTERM ends the
  server within 15 s even with such a request open. If a request announces a body and the
  connection ends before its last part (closed, reset, write side closed, chunked without
  its end or a broken chunk), the route never runs: a command is not carried out and
  nothing is stored. A request with no announced body is complete with its headers.
- A command that returns 503 after a lost answer may or may not have committed. Do not
  guess from the error: repeat the request. The state table makes the second answer final
  and no second task is created.

## Limits

The defaults and the environment variables are in
[database.md](database.md#runner-limits-and-environment): 1,000 stored sessions, 10 live
`RUNNING` sessions, 500 sessions per batch, 20,000 telemetry samples per session and
100,000 event rows per session with the last row reserved. Limits are checked in the
transaction that creates or starts a session, so parallel requests cannot both pass the
last slot.

- A stored-session limit makes `POST /api/v1/sessions` answer 429 `LIMIT_EXCEEDED` and
  store nothing. Nothing is deleted automatically and there is no delete route. Raise
  `OTA_MAX_SESSIONS` and restart, or have an operator remove old sessions outside the
  API.
- A live-session limit makes `start` and `resume` answer 429 and leaves the state
  unchanged. Pause or cancel a `RUNNING` session before starting or resuming another, or
  raise `OTA_MAX_LIVE_SESSIONS` and restart. `pause` and `cancel` are never blocked by
  this limit. A `RUNNING` no-op start or resume does not consume a slot.
- The per-session budgets do not answer 429; they end the session. A tick that would
  exceed the telemetry budget is not executed and the session ends with `RESOURCE_LIMIT`.
  For events the last row is reserved: a tick whose events do not fit before it is not
  executed and only `RESOURCE_LIMIT` is written; a tick or command that fits and fills
  the log up to the row before the reserved one ends the session in the same transaction.
  A living session keeps at least two rows free (one for the next non-cancel event, one
  reserved for `RESOURCE_LIMIT`), so a cancel on an intact log always writes its own
  `SESSION_CANCELLED` event and never `RESOURCE_LIMIT`. If a limit was lowered below the
  rows already stored, the next non-cancel event attempt ends the session the same way
  without its normal event; a no-op command does not trigger it, and cancel still works.
  A finished session keeps its events; you can inspect `RESOURCE_LIMIT` in
  `technician.session_events` or read it directly from `runner.session_events`.
- Changing a limit needs a backend restart because the settings are read at startup. It
  does not change sessions already stored or finished.

## One session fails while others continue

- Failures are classified by **where** they happened: no connection could be obtained
  (opening the transaction, including "too many connections" or a pool timeout), or the
  connection was found unusable (`connection_invalidated` during the operation or COMMIT).
  Neither ever counts as a session error, in load, tick, read-back or pause. While the
  ownership lock connection lives, the task reads back and retries after a short pause;
  the session continues by itself for any outage length. The lock watcher decides when
  ownership is lost.
- Any other tick error is read back once and the same second is attempted again. If it
  fails again at the same second, only that session becomes `RESTART_PAUSED` with reason
  `SESSION_ERROR`; other sessions continue and the process stays alive.
- A damaged checkpoint or log takes out only that session: a RUNNING session whose
  `last_event_id` does not name the exact contiguous event log is paused by takeover as
  `RESTART_PAUSED` / `STATE_UNREADABLE` without writing an event whose number does not fit
  and with its other rows unchanged; other RUNNING sessions are taken over normally. A
  resume answers 200 and leaves such a session in that state. Such a session can still be
  cancelled: it becomes `CANCELLED`, no event is written into the damaged log and one
  `runner: cancelled` line is logged. A speed change on it is 409 with `cancel` as the
  only allowed command, and a `RUNNING` damaged row refuses pause the same way; start on
  a damaged `CREATED` row is 409 naming state `CREATED` and only `cancel` allowed.
  Deleting an accepted report row (the accepted report count no longer equals the
  delivery memory's `delivered_count`) is also `STATE_UNREADABLE`; late and repeated audit
  rows are not accepted reports and do not trigger it.

## Operator log lines

Every pause by the runner, a cancel that could not write an event into a damaged log, and
every failed takeover writes one safe stderr line containing only identity, second, reason,
error kind and SQLSTATE — never SQL, a bind parameter, a driver message, a trigger
message, a URL, seed or hidden state:

```
runner: paused session_id=<uuid> sim_ms=<int> reason=<BACKEND_RESTART|DATABASE_LOST|SESSION_ERROR|STATE_UNREADABLE|RESOURCE_LIMIT> error=<ClassName|none> sqlstate=<5 chars|none>
runner: cancelled session_id=<uuid> sim_ms=<int> reason=STATE_UNREADABLE error=StateUnreadable sqlstate=none
runner: takeover failed session_id=<uuid|none> sim_ms=<int|none> reason=<...> error=<ClassName> sqlstate=<...>
```

An ordinary operator pause, resume, cancel or speed change writes no extra runner log
line: its `SESSION_PAUSED`, `SESSION_RESUMED`, `SESSION_CANCELLED` or `SPEED_CHANGED`
event is the record. The `cancelled` line is written only when the event cursor does not
fit the log: the session becomes `CANCELLED`, no event is written and the existing log is
left as it is. A resume that finds a damaged log and moves an operator-paused session to
`RESTART_PAUSED` writes the `paused` line and no event.

The normal takeover records one `paused` line per paused session after its transaction
commits. A takeover that ends a session at the event-row budget writes `RESOURCE_LIMIT`
and records one `paused` line with `reason=RESOURCE_LIMIT` and `error=none`; the session
is `FINISHED`, not paused. A task pause (`SESSION_ERROR` or `STATE_UNREADABLE`) that ends
a session at the event-row budget logs `paused` with `reason=RESOURCE_LIMIT` and the
error kind and SQLSTATE of the failing operation. A `SESSION_ERROR` line carries the
error kind and SQLSTATE of the failing operation (for example a raising trigger is
`RaiseError` / `P0001`); it carries no trigger message. A task must never end with an
unretrieved asyncio exception.

### The log file

`OTA_LOG_FILE` is optional. When it names a file, the server writes every line of its
terminal log there as well, with the time in UTC and the level before it: the web server's
own lines, the errors of the API and the operator lines above. As on the terminal there
are no access lines, no submitted values and no passwords. A file ends at 10 MiB; it is
then renamed to `<name>.1`, and four older files are kept (`.1` to `.4`), so the log never
takes more than five files or 50 MiB. Without the setting, or with an empty one, there is
no file.

The folder must exist and allow new files, and each server needs a file of its own. If
the file cannot be written, the start ends with one sentence that names the setting and
the reason, and exit status 1; nothing has been started then. If writing fails later, for
example on a full disk, the server says so once on the terminal and goes on. In
containers Docker keeps the terminal log with the same limits, five files of 10 MiB, and
this setting is not needed.

## Full-check commands

Use only a disposable `_test` database (never port 5432):

```bash
./scripts/check-m1.sh                       # no database
./scripts/check.sh                          # static checks + all tests, including the long process tests
./scripts/test-db.sh uv run --frozen pytest -m runner_process -o addopts=""
```

CI runs the non-process backend suite in four disjoint jobs — `backend-unit` (no
database), `backend-integration-1`, `backend-integration-2` and `backend-integration-3`
(PostgreSQL service) — plus `backend-static` for the lockfile, export and Ruff checks.
The `backend-coverage` job checks that the four parts cover every
`-m "not runner_process"` test exactly once and reports one combined coverage result
for all of them. The long process tests stay
out of those parts and run in the dedicated `runner-process` job, which has no
PostgreSQL service container: it pins `ubuntu-24.04`, puts the runner image's
PostgreSQL 16 programs (`/usr/lib/postgresql/16/bin`) on `PATH`, and runs
`scripts/test-db.sh` so the database crash test can stop and restart the same local
cluster. That job also runs the controls recovery tests marked `runner_process`. The
job was exercised as a normal user in an Ubuntu 24.04 container with PostgreSQL 16.16;
the hosted machine itself has not been run from here.


## Stored policy and the assessment checkpoint

A stored session uses the policy row named by its `policy_hash`, not the default used for
new sessions: `seed` writes both 1.0.0 and 1.1.0, the canonical text is checked against the
hash, and an unknown or damaged row is refused (STATE_UNREADABLE) and never replaced.
Resuming a session created before the policy update keeps 1.0.0 and its old stall texts;
new sessions use 1.1.0. Diagnostic checkpoint memory version 2 remembers the low-rate
pattern start; a version 1 checkpoint is converted once from the stored delivered reports,
so a restart in the middle of the pattern gives the same checks and assessment. The
assessment is derived only from the checks of the present second.


## Public numbers and the assessment event in recovery

On restart the runtime reads the last stored ASSESSMENT_CHANGED body, verifies the
public numbering (`last_public_id` equals both the public count and the highest
public id), and continues without writing a duplicate assessment event. Commands and
restart pauses write no assessment. ASSESSMENT_CHANGED is written in the same tick
transaction after finding events and before SESSION_FINISHED, and counts in the
event-row limit. SESSION_STARTED and SESSION_RESUMED carry schema version 2 with the
engine version; older version 1 events remain readable. A version 1 diagnostic
checkpoint is compared in its own form (version 1, no low-pattern start) and resumes;
a damaged checkpoint is still refused.


## Bundle barrier at restart

A bundle session stops once at its barrier second inside the tick transaction, with
`SESSION_PAUSED` reason `BARRIER`, no ASSESSMENT_CHANGED and no later event of that tick.
A restart at the barrier leaves the paused session paused; a resume continues from the
same second and never stops at the barrier again. The barrier is stored with the
comparison, not in the session, so the tick asks the comparison membership under the
session row lock.


## Connections at shutdown

The signal handler stops the stream readers and arms one ten-second timer for every
connection still open. When it fires, the remaining transports are aborted rather
than politely closed; a client that stops reading a queued large report therefore
cannot hold up shutdown past the limit. A slow client that completes inside the ten
seconds still gets the whole answer.
