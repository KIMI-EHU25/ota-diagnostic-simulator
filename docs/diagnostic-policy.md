# Diagnostic policy v1

The default profile is `backend/ota_sim/diagnostics/policy_v1.json`. It is loaded once as
an immutable Pydantic model by `load_policy_v1()`. The policy version is `1.0.0` and its
canonical SHA-256 hash is
`a3f4b7dd72a2d75b883e5e927aa718a581679bce4f6040053d6646df774db472`.
Every finding records that version and hash. Changing an injected scenario duration does not
change this file, the loaded policy, or its hash.

All numbers below are proposed synthetic defaults for an educational simulator. They are
not Tesla thresholds, network-service limits, or claims about real vehicles.

## Thresholds and units

| Setting | Default | Meaning |
|---|---:|---|
| Expected heartbeat | 5,000 ms | Default report cadence advertised by the policy profile |
| Telemetry stale after | 3 heartbeat intervals (15,000 ms at default) | Age of the last delivered heartbeat |
| Telemetry recovery | 2 fresh heartbeat reports, 5,000 ms apart | Required fresh evidence to close stale |
| Download stalled after | 120,000 ms | Unchanged retained bytes while connected and DOWNLOADING |
| Low-throughput window | 30,000 ms | Complete trailing retained-byte delta window covering at least 30,000 ms |
| Low-throughput level | strictly less than 2 Mbps, greater than zero | Mean payload rate for low condition |
| Low-throughput sustain | 60,000 ms | Duration the complete window condition must hold |
| Low-throughput recovery | at least 3 Mbps for 30,000 ms | Clear condition, or confirmed transfer completion |
| Display mismatch | strictly greater than 10 percentage points | Retained progress minus displayed progress |
| Display mismatch sustain | 30,000 ms | With continuing progress and fresh reports |
| Display mismatch clear | absolute gap at most 2 points for 15,000 ms | Or a synchronized successful terminal report |
| Finding cooldown | 30,000 ms | After recovery; plus full new evidence before reopening |
| Excessive retries | more than 5 in trailing 600,000 ms | Sixth retry opens; retry window spans stages |
| Retry clear | 600,000 ms without retries plus resumed progress | Clear after quiet retry activity |
| Evidence sample limit | 16 | First half and last half retained as references |

The expected-heartbeat field is the only cadence source. An alternate pre-agreed cadence is
a visibly different frozen policy profile (different `profile`, expected heartbeat and
hash) and expires after three of those intervals. Tests use an independent 1,000 ms profile
to show that stale opens at 3,000 ms rather than silently borrowing the default 5,000 ms.

## Rule table

| Code | Classification | Severity | Evidence | Trigger summary | Clear / end |
|---|---|---|---|---|---|
| `DOWNLOAD_STALLED` | OBSERVED_SYMPTOM | HIGH | STRONG | Fresh connected incomplete DOWNLOADING with unchanged retained bytes for ≥120 s since the last increase or first eligible sample | Two successive increasing retained samples, confirmed transfer completion; `ENDED_UNRESOLVED` on confirmed terminal failure |
| `NETWORK_THROUGHPUT_LOW` | OBSERVED_SYMPTOM | MEDIUM | STRONG | Complete 30 s mean payload rate with 0 < mean < 2 Mbps, sustained 60 s, connected and progressing | Mean ≥3 Mbps sustained 30 s or transfer completion; no evaluation during verification, installation, retry wait or transfer pause |
| `PROGRESS_REPORTING_MISMATCH` | OBSERVED_SYMPTOM | MEDIUM | STRONG | Retained progress minus displayed progress >10 points for ≥30 s with continuing progress and fresh reports | Absolute gap ≤2 points for ≥15 s or synchronized successful terminal report |
| `TELEMETRY_STALE` | OBSERVABILITY_GAP | MEDIUM | STRONG | Age since last delivered heartbeat (or expected stream start) ≥3 heartbeat intervals | Two consecutive fresh heartbeat reports 5 s apart; no cooldown is applied to telemetry loss |
| `EXCESSIVE_RETRIES` | OBSERVED_SYMPTOM | MEDIUM | STRONG | More than 5 retry increments in the trailing 10 minutes | 10 minutes without retries plus resumed progress; retry window spans stages |

The policy only classifies the observations it can support. It does not claim a root cause.
`POSSIBLE_CONTRIBUTOR` and evidence grade `MODERATE` belong to controlled group association
diagnostics in later milestones; this M1 policy never emits them or a confidence percentage.
Every emitted finding has evidence grade `STRONG` because each requires the complete measured
rule. `LIMITED` is reserved for explicit hypothesis-only outputs that M1 does not produce.

## Evaluate every virtual second

`DiagnosticEngine.evaluate(history, evaluation_sim_ms)` advances internal second-by-second
evaluation over the virtual time since its previous call. The pure replay helper
`evaluate(observations, policy, evaluation_sim_ms)` creates a fresh engine and walks from
time zero to the evaluation time. Duration checks use `now - pending_start >= threshold`;
the boundary timestamp itself is evaluated first, so a threshold is met at equality.

Sample and rule handling:

- Only delivered observations at or before the evaluation time are considered. Nothing is
  predicted or interpolated into a missing interval. Every accepted report counts in source
  order, even when several arrive in one evaluation tick; staleness is decided only after
  all reports for that tick are accepted.
- Every report is evaluated with the tick's time, in source order. An earlier report of a
  tick may start or reset a timer, suspend, clear a stall by two successive increases, or
  open `EXCESSIVE_RETRIES` by count. An elapsed-duration completion — opening or resuming
  stall/LOW/mismatch, clearing LOW/mismatch by sustained condition, or clearing retries by
  the 600 s quiet time — is allowed only when the last report accepted for that tick is
  evaluated. Earlier same-tick reports still reset timers and can therefore prevent the
  last report from completing a duration.
- The heartbeat flag governs `TELEMETRY_STALE` only. Every accepted report — including a
  transition report with `heartbeat=False` — is evidence of stage, connection, retained
  bytes, retry counters and completion for the four non-stale rules.
- A heartbeat is overdue when `now - delivered time of the last accepted heartbeat >= 5 s`
  (the policy interval) and no report was accepted this tick. While overdue, the four
  non-stale rules are held: no finding opens, resumes, clears or refreshes and duration
  state stays unchanged. `TELEMETRY_STALE` is not held. A late heartbeat with no source gap
  continues the existing timers; a heartbeat with a source gap resets pending windows when
  it is accepted. Transition reports still act at once. Before the heartbeat is overdue, a
  duration may complete on any second.
- If telemetry is not stale, reports delivered in the same tick as a terminal report are
  evaluated first in source order under the same-tick rule; none of them is the last report,
  so none may complete an elapsed duration. Then the terminal report is handled. If
  telemetry is stale, the terminal report is handled directly.
- History is sorted by delivery order with source sequence as the tie-break, duplicates are
  ignored, and a snapshot with a source timestamp older than the latest accepted snapshot
  cannot replace current state or reset freshness. A higher sequence at the same source time
  is accepted, because it is not older evidence.
- Stage-specific rules use a contiguous fresh suffix of the relevant stage. Contiguity is
  judged from source timestamps: a source heartbeat cadence at the expected interval stays
  one run when delivery latency varies (for example alternating 0 s and 1 s), while a
  genuinely missing heartbeat is held by the overdue rule above. Any accepted report —
  heartbeat or transition — whose source time is more than 5 s after the previous accepted
  report resets pending windows before it is evaluated; the heartbeat-to-heartbeat reset
  stays. Pending windows include timer starts for stall/LOW/mismatch, low recovery, mismatch
  clear, and the 600 s retry quiet clock. A stale gap suspends other conclusions and clears
  their pending windows. A newer report after a gap cannot reuse pre-gap samples to
  establish a duration.
- A low-throughput window is the trailing contiguous segment covering at least the
  30,000 ms policy window. If the cadence does not land exactly 30 s back (for example an
  agreed 4 s profile), the shortest segment covering at least 30 s is used. Its endpoints
  and span are measured from **source** timestamps, and its measured span is the
  denominator of the mean rate. Sustained and recovery timers remain on delivered time.
- Freshness and recovery consider reports with `heartbeat=True` only. A heartbeat sample is
  fresh when `now - source_sim_ms < 3 × expected heartbeat`. A transition-only report with
  `heartbeat=False` never refreshes freshness or counts toward recovery. Freshness is never
  inferred from runner events, keepalives, repainting, database writes, or receipts without
  an allowed source timestamp. A full terminal report ends staleness even when its heartbeat
  flag is false.
- `TELEMETRY_STALE` opens at age ≥15 s (default), or at 15 s after expected stream start if
  no heartbeat ever arrived. It clears only after two consecutive accepted fresh heartbeat reports
  spaced by the expected heartbeat. One fresh report is not called recovery. Its
  `last_report_sim_ms`, `last_reported_stage` and sample reference describe the last
  accepted report of any kind, while opening time and `age_ms` come from the last accepted
  heartbeat; the threshold text says "no heartbeat".
- For `PROGRESS_REPORTING_MISMATCH`, an evaluated report that does not qualify resets the
  pending open or resume timer, whether the finding is OPEN, SUSPENDED or absent. A
  synchronized report therefore resets a suspended occurrence's pending resume timer; it
  does not keep running toward a resume.
- While stale, only `TELEMETRY_STALE` can open. Previously OPEN findings become SUSPENDED
  with reason `TELEMETRY_STALE`; their earlier evidence remains. No counter is treated as
  zero and no transfer claim is derived from frozen values.
- When fresh data returns, the suspended rules run again from the fresh epoch only. A rule
  can verify recovery (clear condition satisfied by fresh evidence), resume the same
  occurrence after full fresh evidence, or remain SUSPENDED as insufficient follow-up. It is
  never closed merely because messages were absent. A confirmed terminal failure closes
  every unresolved finding as `ENDED_UNRESOLVED`; that is not a recovery.
- For a rollback, unchanged-byte timing restarts at the rollback sample. Explicit
  disconnection suppresses connected-stall claims; new evidence must start after
  reconnection.
- For retries, the first accepted cumulative counter is a baseline, not evidence of
  increments. Only observed increases count. Only the first report accepted after
  `TELEMETRY_STALE` opened spans the unknown period: its increment is not counted. Every
  later increment is counted at its arrival time, also while telemetry is still stale. An
  increment that arrives after a gap which never became stale was observed and is counted
  at arrival. "Progress resumed" means retained bytes rise between two accepted reports,
  both inside the current fresh epoch and both being the report that carried the last
  counted retry or a later report in **source order** (not delivery time). Bytes from before
  a stale period are never a baseline. A suspended `EXCESSIVE_RETRIES` occurrence clears
  after 600 s of fresh quiet reports with that kind of progress; a source gap restarts the
  quiet clock.
- A confirmed failure closes unresolved findings with `ENDED_UNRESOLVED`. A terminal
  `COMPLETED` report ends telemetry staleness; it clears a transfer claim only when the
  retained byte count is the full package size, and clears a mismatch only when the
  displayed and retained progress agree within the normal 2-point tolerance. Otherwise
  those findings remain active and the summary is not normal.

## Lifecycle, dedupe and cooldown

Findings are identified by code and `scope="session"` (the M1 scope). At most one OPEN or
SUSPENDED occurrence exists for a code/scope. An occurrence keeps a deterministic
`occurrence_id`, `first_seen_sim_ms`, `detected_sim_ms`, `last_seen_sim_ms`, optional
`resolved_sim_ms`, status, resolution and full `evidence_history`.

Statuses are `OPEN`, `SUSPENDED`, `RESOLVED` and `ENDED_UNRESOLVED`. `RESOLVED` always means
`RECOVERED`; `ENDED_UNRESOLVED` is distinct. Recovery is a lifecycle event, not a finding
code. After recovery, a 30 s cooldown and fresh full-threshold evidence are required before
the next occurrence. Telemetry loss and explicit terminal failures do not get this cooldown.

Each lifecycle change creates a `DiagnosticEvent` with an `event_index`, event type, virtual
time, code, occurrence ID, status after and the evidence snapshot. Earlier evidence entries
are appended, never replaced. `last_seen_sim_ms` advances only while an active rule is
supported by observed data; status changes record the evidence that caused them.

## Evidence and technician fields

Every finding carries: code; classification; severity; evidence grade; sample references;
compared values; threshold text; virtual detection time; first-seen and last-seen times;
status; policy version and hash; a concrete suggested next check; and a bounded uncertainty
statement. Compared values use strings for non-integer decimals and contain no fabricated
confidence or percent score.

Examples of compared values are:

- DOWNLOAD_STALLED: retained bytes, retained percent, displayed percent, unchanged elapsed
  milliseconds, reported throughput, connected flag and stage;
- NETWORK_THROUGHPUT_LOW: mean Mbps over the complete window, window length and count of
  supporting samples;
- PROGRESS_REPORTING_MISMATCH: retained percent, displayed percent, signed gap in points,
  reported throughput, continuing-progress flag and evaluation time;
- TELEMETRY_STALE: report age, last report time, expected heartbeat and expected stale age;
- EXCESSIVE_RETRIES: retry count in the trailing window, window length and threshold.

Next checks describe a useful local step (confirm freshness, compare a second link, inspect
the display versus delivered bytes) rather than claiming a server, Wi-Fi, region or vehicle
root cause. Uncertainty states what the observation cannot establish.

## Summary values and priority

Session summaries are never findings. Priority is:

1. fresh confirmed failure — `CONFIRMED_FAILURE`;
2. unavailable evidence — `INSUFFICIENT_EVIDENCE`;
3. supported abnormal observation — `ABNORMAL_OBSERVATION`;
4. normal — `NORMAL_OPERATION`.

`INSUFFICIENT_EVIDENCE` is also used when fewer than two fresh valid samples exist, when
only suspended findings await fresh follow-up, or when no usable observation exists.
`NORMAL_OPERATION` requires two valid fresh samples unless a valid terminal report exists.
Source constants `NORMAL_OPERATION` and `INSUFFICIENT_EVIDENCE` are summary values only and
never appear in persisted findings. `DiagnosticResult.summary_evidence_grade` grades the
session summary: unknown/insufficient summaries carry `INSUFFICIENT`; normal, confirmed
failure and supported abnormal summaries carry the strongest applicable evidence grade
(`STRONG` for the current measured rules).

## Known limitations at M1

- Retry windows are stage-independent and tested across stage changes. Fleet association
  (`POSSIBLE_SHARED_INFRASTRUCTURE_ISSUE`) is a later controlled-group feature and is not
  emitted by this milestone's engine; its shared clock is not simulated here. No fleet
  accuracy claim is made.
- No diagnosis identifies a root cause. Throughput, stall, mismatch and stale observations
  cannot by themselves distinguish Wi-Fi, cellular, server, display-client or measurement
  causes.
- No human performance, minutes-saved or financial claim is part of this policy.
