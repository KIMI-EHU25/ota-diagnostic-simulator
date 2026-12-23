# Virtual clock, tick order and measurement model

## Time model

- `sim_ms` is an integer number of milliseconds from session start. It is incremented only
  by the simulation. It never uses wall time.
- One tick is always 1000 ms of simulation. `SimulationEngine.step()` advances exactly one
  tick and rejects a step after a terminal state.
- The default heartbeat is every 5000 ms of simulation, aligned to the session start. The
  first `DOWNLOADING` entry is at 40000 ms by default, so its local `t=0` is also a heartbeat
  boundary. In the tables and tests `t` means `(sim_ms - first_downloading_sim_ms) / 1000`.
- UTC audit time is stored separately. `AuditJournal.record()` stores a timezone-aware UTC
  timestamp and a monotonically increasing per-session `session_sequence` for observation,
  transition and diagnostic events. It is an audit record, never an input to work, freshness,
  threshold, deduplication or completion calculations. `HeadlessRunner` accepts an optional
  audit clock so tests can prove that changing it cannot change a result.
- Wall time does not appear in any diagnostic result, calculation, sample timestamp or state
  transition.

## Default healthy timeline

The default pre-download stage durations are 1 s `IDLE`, 4 s `UPDATE_AVAILABLE`, 20 s
`PRECHECK`, and 15 s `CONNECTING`, for a first `DOWNLOADING` entry at `sim_ms=40000`.

| `sim_ms` | Event |
|---:|---|
| 0 | Initial IDLE snapshot delivered (sequence 1, heartbeat boundary) |
| 1,000 | IDLE → UPDATE_AVAILABLE |
| 5,000 | UPDATE_AVAILABLE → PRECHECK |
| 25,000 | PRECHECK → CONNECTING (20 s precheck passed) |
| 40,000 | CONNECTING → DOWNLOADING (t=0) |
| 440,000 | t=400: 500,000,000 bytes retained, 50% displayed |
| 840,000 | t=800: download completes; VERIFYING entered |
| 900,000 | t=860: VERIFYING → READY_TO_INSTALL |
| 905,000 | t=865: READY_TO_INSTALL → INSTALLING (5 s ready hold) |
| 1,085,000 | t=1045: INSTALLING → POST_INSTALL_CHECK (180 s install) |
| 1,095,000 | t=1055: POST_INSTALL_CHECK → COMPLETED |

The first download entry is aligned to a heartbeat. Every subsequent report boundary in the
core fixtures is also aligned or a transition boundary. A heartbeat/transition collision
produces one full observation for that tick, not two.

## Heartbeat and observation delivery

One `ObservationCandidate` is returned per due tick:

- a candidate is due when the stage changed, the run is terminal, or
  `sim_ms % heartbeat_ms == 0`;
- the candidate contains an `ObservationPayload` (allowlisted fields only), its source time
  and a heartbeat flag; it is full, not a delta;
- the initial snapshot at `sim_ms=0` is always full and is flagged as a heartbeat boundary;
- the `ObservationSequencer` assigns one source sequence per **generated** report. If a
  delivery is suppressed, the sequence is consumed but no `ObservedSnapshot` reaches the
  observation history. A later resumed report therefore has a visible sequence gap.
- suppression is a delivery-layer experiment (`after_download_ms`, optional
  `resume_at_download_ms`). It is never part of the diagnostic policy or diagnostic input.
  A report at exactly `t=400` is delivered before suppression takes effect; suppression
  applies strictly after that boundary and ends at the inclusive resume boundary.
- A delivered terminal report is full and has `terminal_report=True`. Its source and
  delivery times equal the terminal tick. If delivery is suppressed at that tick, the
  technician observes no terminal report and the observed outcome remains `UNCONFIRMED`.

Freshness is measured from the **source** timestamp of the last accepted report with
`heartbeat=True` (or from expected stream start when no heartbeat has arrived). A
transition-only report with `heartbeat=False` does not refresh freshness, start recovery or
count toward the two-report recovery. Two fresh heartbeat reports must be consecutive and
spaced by the expected heartbeat interval; while stale, a heartbeat closer than that
interval to the previous recovery heartbeat becomes the new first one. A delivered
COMPLETED report, even with `heartbeat=False`, clears staleness; FAILED and CANCELLED
terminal reports end it as ENDED_UNRESOLVED. Runner activity, a chart redraw, an SSE
keepalive or another non-observation signal cannot refresh it. The diagnostic engine has
no parameter through which such a signal could enter. An explicitly terminal delivered
snapshot does not age further.

Contiguity is judged from source timestamps. Reports whose source heartbeats are spaced by
the expected cadence remain one stage run even when delivery latency alternates between
0 s and 1 s. A heartbeat is overdue when the delivered time of the last accepted heartbeat
is at least one expected interval old and no report was accepted this tick. While overdue,
the four non-stale rule timers are held: no finding opens, resumes, clears or refreshes.
TELEMETRY_STALE is not held. A late heartbeat without a source gap continues the timers;
one with a source gap resets pending windows when accepted; transition reports act at once.
Before the heartbeat is overdue, a duration may complete on any second.

Within a tick, reports are evaluated in source order using that tick's evaluation time.
An earlier report may start or reset a timer, suspend, clear a stall by two successive
increases, or open retries by count. Completion of an elapsed duration — stall or LOW or
mismatch open/resume, LOW/mismatch clear, or the 600 s retry quiet time — is allowed only
when the last report of the tick is evaluated. Reports delivered alongside a terminal
report, when telemetry is not stale, are evaluated first under this rule (none of them is
last), and the retry count rule is then applied to the terminal report itself before the
terminal stage is handled: increments it carries can open or resume EXCESSIVE_RETRIES, but
no duration may complete on it and no other rule is evaluated on it. Any accepted report —
heartbeat or transition — whose source time is more than one heartbeat interval after the
previous accepted report resets pending windows, including recovery/clear timers and the
retry quiet clock, before it is evaluated. A gap of more than one expected interval
between consecutive accepted heartbeats resets the same pending windows even when
transition reports fill the interval (the heartbeat-gap reset). After a gap the new run
starts at the first report accepted after it: a stall timer begins at that report's
delivered time, and a LOW window can use only post-gap samples (it still needs a complete
30 s span).

For retries, an increment is not counted when its report is the first one accepted after
TELEMETRY_STALE opened, or when its source time is more than `telemetry_stale_after_ms`
(15 s by default) after that of the previous accepted report. Every other increment counts
at its delivery time, including increments that arrive while TELEMETRY_STALE is open.
After a recovery, a counted retry must be carried by a report whose source time is at or
after the first recovery heartbeat; the trailing 600 s window and every retry event time
still use delivery time, and the 600 s quiet clock starts at the delivery time of that
first recovery heartbeat. The "at or after the last counted retry" test for progress is in
source order: both reports must be the carrier report or later, not merely delivered at or
after its delivery time.

The 30 s low-throughput window and its mean payload rate use **source** timestamps, while
sustained and recovery timers use delivered time. Other finding durations use the delivered
timestamp of accepted reports, so a constant delivery latency shifts a finding by that
latency only while telemetry stays fresh. With five-second reports and a constant six-second
delivery latency, the same stall, low-throughput and mismatch findings appear no later than
six seconds after their zero-latency times. From 11 s of constant latency, reports are
already old enough for TELEMETRY_STALE to open before the shifted finding completes, so
telemetry goes stale instead of the finding opening.

## Tick phase order

The engine exposes phase checkpoints for assertions. The headless composition adds the
observation and diagnostic phases. The order on every tick is:

1. `apply_scheduled_inputs` — scheduled delivery/fault boundaries associated with this tick;
2. `advance_work` — increment the clock/work for this 1000 ms tick;
3. `commit_transitions` — commit any valid state transition and watchdog result;
4. `deliver_due_observations` — admit/deliver a due full snapshot in sequence order;
5. `evaluate_rules` — advance diagnostics to this virtual second;
6. `persist_results` — retain the complete diagnostic result before exposing it (in M1 this
   is process-local headless retention; durable storage is intentionally out of scope);
7. `emit` — add only newly produced lifecycle events to the emitted stream.

The engine's own phase hooks cover steps 1–3. `HeadlessRunner` records the full sequence
and every `TickRecord` in the tests has exactly this order. Each tick record also carries the
retained-byte and transferred-byte deltas and the transitions actually committed, so a
scheduled pause before work is visible as zero byte delta on that tick. Scheduled checks
and work are applied before transitions and observations; diagnostics never run before
delivery at the same timestamp. All reports delivered for a tick are accepted in source
order before staleness is decided; the four non-stale rules then evaluate each accepted
report in that order, so earlier reports still reset timers and open retries by count,
subject to the last-report duration rule above. At tick boundaries the implementation first
advances work and checks completion,
then checks limits and timeouts, then builds the due report.

## Same-tick boundary rules

- **Final byte**: at 799 s the healthy run is still `DOWNLOADING` at 998,750,000 retained
  bytes. At 800 s the final byte arrives, the state commits to `VERIFYING`, and the full
  terminal-stage-boundary observation reflects 1,000,000,000 bytes. A partial final tick is
  capped at the package size and the leftover fraction is discarded.
- **Watchdog**: a run whose `watchdog_ms` equals the healthy completion time (1,095,000 ms)
  completes, because valid completion is committed before the watchdog check. Setting the
  watchdog one tick earlier ends the private run as `FAILED` with `SIM_TIMEOUT`. A watchdog
  stop does not create a vehicle report: the last delivered observation is not terminal
  and the observed outcome remains `UNCONFIRMED`. The default watchdog is 14,400,000
  simulated ms (4 simulated hours).
- **Outage zero**: an outage at download t=0 is applied before any bytes: the stage reaches
  `TRANSFER_PAUSED` at t=0 with zero retained/transferred delta for the full 20 s. An outage
  at t=100 pauses at t=100 and reaches `CONNECTING` at t=120.
- **Heartbeat collision**: when a heartbeat is due on a transition tick, there is one
  candidate and it has `heartbeat=True`.
- **Timeout and heartbeat**: an actual-stall run retains 500,000,000 bytes from t=400,
  opens `DOWNLOAD_STALLED` at t=520, fails at t=700 with observed `TRANSFER_TIMEOUT`, and
  ends without a recovery event.

`HeadlessRunner(max_ticks=...)` implements an independent batch tick ceiling. Reaching it
stops the loop with the state still active (`PENDING` outcome); it does not claim a vehicle
failure or emit a terminal vehicle report.

## Measurement model

- Package sizes and progress use decimal bytes. `10 Mbps` means 10,000,000 bits per virtual
  second, i.e. 1,250,000 bytes per 1000 ms tick. Decimal arithmetic is used for capacity and
  the fractional carry, not binary megabytes.
- `downloaded_bytes` is retained useful progress in `[0, package_size_bytes]`.
  `transferred_bytes` is cumulative transmitted payload, including payload later discarded
  by an explicit checkpoint loss. It is monotonic, at least `downloaded_bytes`; redundant
  bytes are their difference. The simulator never rolls retained bytes back except at an
  explicitly configured checkpoint loss.
- The per-tick byte capacity is
  `bandwidth_mbps * 1_000_000 / 8 * (tick_ms / 1000)`. Fractional byte carry is a decimal
  value in the state and is carried to the next tick. At 10 Mbps a 1,000,000,000-byte
  transfer takes exactly 800 simulated seconds after `DOWNLOADING` entry, with no extra
  conversion penalty.
- The checkpoint-loss fixture uses a 1000-byte package and 600 bytes/s: transmit 600 bytes,
  roll back 100 to 500 retained, wait, retry and deliver 500 more. The final counters are
  retained 1000, cumulative 1100, redundant 100, one retry. A clean run has cumulative ==
  retained and never decreases.
- Displayed progress is clamped to `[0, 100]`. Package size must be positive, bandwidth
  cannot be negative, non-finite bandwidth and malformed values are rejected, and zero
  throughput is valid. No ETA is computed or included in the observation schema, so no ETA
  can be fabricated when throughput is zero.
- Allowed playback values are 1, 5, 10, 30, 60 and 120 plus `instant`. The M1 core includes
  a strict validator for this set; actual timed scheduling is a later runner/API concern.

## Seed and determinism

The core fixtures use seed 42 and no jitter. The simulator uses arithmetic and fixed
schedules; it does not draw random numbers. The seed is nevertheless a validated config
field so the later checkpoint and replay layers have a stable input. Identical input values
produce identical states, counters, observations, findings and events; UTC audit values
are excluded from that comparison by construction.
