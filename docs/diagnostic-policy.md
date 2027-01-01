# Diagnostic policy v1

Two packaged profiles are immutable Pydantic models. `policy_v1.json` is version `1.0.0`
(hash `a3f4b7dd72a2d75b883e5e927aa718a581679bce4f6040053d6646df774db472`); the
default for new sessions, `policy_v1_1.json`, is version `1.1.0` (hash
`1f81c4333df26fd1ed7f2272521a67bb1628ed5e629deabe543a4d88bd534747`).
Every finding records its own policy version and hash. A stored session keeps the policy
row whose text hashes to its stored hash; a missing or damaged row is refused and never
replaced by the newest profile. Seed writes both rows. The versions differ only in the
DOWNLOAD_STALLED uncertainty and next-check texts and in the new VERIFICATION_FAILED rule:
CRITICAL, opened in the tick of a delivered final report that says FAILED with that
`failure_code`, and never closed. Numbers, thresholds, times, severities and grades of the
five original rules are equal in both. Changing an injected scenario duration does not
change a file, a loaded policy or a hash.

All numbers below are proposed synthetic defaults for an educational simulator. They are
not Tesla thresholds, network-service limits, or claims about real vehicles.

## Thresholds and units

| Setting | Default | Meaning |
|---|---:|---|
| Expected heartbeat | 5,000 ms | Default report cadence advertised by the policy profile |
| Telemetry stale after | 3 heartbeat intervals (15,000 ms at default) | Age of the last accepted heartbeat's source time (or expected stream start) |
| Telemetry recovery | 2 fresh heartbeat reports, 5,000 ms apart | Required fresh evidence to close stale; a delivered COMPLETED report also closes it |
| Download stalled after | 120,000 ms | Unchanged retained bytes while connected and DOWNLOADING |
| Low-throughput window | 30,000 ms | Complete trailing retained-byte delta window covering at least 30,000 ms |
| Low-throughput level | strictly less than 2 Mbps, greater than zero | Mean payload rate for low condition |
| Low-throughput sustain | 60,000 ms | Duration the complete window condition must hold |
| Low-throughput recovery | at least 3 Mbps for 30,000 ms | Clear condition, or confirmed transfer completion |
| Display mismatch | strictly greater than 10 percentage points | Retained progress minus displayed progress |
| Display mismatch sustain | 30,000 ms | With continuing progress (rising retained bytes) and fresh reports |
| Display mismatch clear | absolute gap at most 2 points for 15,000 ms | Or a synchronized successful terminal report |
| Finding cooldown | 30,000 ms | Gates reopening after recovery at R (earliest R+30,000 ms); evidence is counted only from R |
| Excessive retries | more than 5 in trailing 600,000 ms | Sixth counted retry opens; retry window spans stages |
| Retry clear | 600,000 ms without retries plus resumed progress | Clear after quiet retry activity |
| Evidence sample limit | 16 | First half and last half retained as references |

The expected-heartbeat field is the only cadence source. An alternate pre-agreed cadence is
a visibly different frozen policy profile (different `profile`, expected heartbeat and
hash) and expires after three of those intervals. `HeadlessRunner` raises `ValueError` when
the configuration's `heartbeat_ms` differs from the policy's `expected_heartbeat_ms`; the
message names both values, so a run is accepted only with a matching independent profile
(for example `heartbeat_ms=10000` with a 10 s profile). Tests use an independent 1,000 ms
profile to show that stale opens at 3,000 ms rather than silently borrowing the default
5,000 ms.

## Rule table

| Code | Classification | Severity | Evidence | Trigger summary | Clear / end |
|---|---|---|---|---|---|
| `DOWNLOAD_STALLED` | OBSERVED_SYMPTOM | HIGH | STRONG | Fresh connected incomplete DOWNLOADING with unchanged retained bytes for ≥120 s since the last increase or first eligible sample | Two successive increasing retained samples, confirmed transfer completion; `ENDED_UNRESOLVED` on confirmed terminal failure |
| `NETWORK_THROUGHPUT_LOW` | OBSERVED_SYMPTOM | MEDIUM | STRONG | Complete 30 s mean payload rate with 0 < mean < 2 Mbps, sustained 60 s, connected and progressing | Mean ≥3 Mbps sustained 30 s (any mean below 3 Mbps resets the recovery timer) or transfer completion; no evaluation during verification, installation, retry wait or transfer pause |
| `PROGRESS_REPORTING_MISMATCH` | OBSERVED_SYMPTOM | MEDIUM | STRONG | Retained progress minus displayed progress >10 points for ≥30 s with continuing progress (rising retained bytes) and fresh reports | Absolute gap ≤2 points for ≥15 s or synchronized successful terminal report |
| `TELEMETRY_STALE` | OBSERVABILITY_GAP | MEDIUM | STRONG | Age since the last accepted heartbeat's source time (or expected stream start) ≥3 heartbeat intervals | Two consecutive fresh heartbeat reports 5 s apart, or a delivered COMPLETED report; a FAILED or CANCELLED report ends it as ENDED_UNRESOLVED; no cooldown is applied to telemetry loss |
| `EXCESSIVE_RETRIES` | OBSERVED_SYMPTOM | MEDIUM | STRONG | More than 5 counted retry increments in the trailing 10 minutes | 10 minutes without retries plus resumed progress; retry window spans stages |
| `VERIFICATION_FAILED` (policy 1.1.0) | OBSERVED_SYMPTOM | CRITICAL | STRONG | A delivered final report says FAILED with `failure_code` `VERIFICATION_FAILED` | Never closed; a terminal finding |

The policy only classifies the observations it can support. It does not claim a root cause.
`POSSIBLE_CONTRIBUTOR` and evidence grade `MODERATE` belong to controlled group association
diagnostics in later milestones; this M1 policy never emits them or a confidence percentage.
Every emitted finding has evidence grade `STRONG` because each requires the complete measured
rule. `LIMITED` is reserved for explicit hypothesis-only outputs that M1 does not produce.
`CRITICAL` is used only by the explicit `VERIFICATION_FAILED` rule in policy 1.1.0;
policy 1.0.0 has no `CRITICAL` rule.

## Evaluate every virtual second

`DiagnosticEngine.evaluate(history, evaluation_sim_ms)` advances internal second-by-second
evaluation over the virtual time since its previous call. The pure replay helper
`evaluate(observations, policy, evaluation_sim_ms)` creates a fresh engine and walks from
time zero to the evaluation time. Evaluation ticks stay on whole seconds of `sim_ms`: a
query at a non-aligned time is answered at that time without moving the grid, so after a
query at 12,345 ms the next tick is 13,000 ms. A duration whose pending start is on the
whole-second grid therefore completes on a whole-second tick; with flat bytes, queries at
12,345 ms and 200,000 ms open `DOWNLOAD_STALLED` at 120,000 ms, not 120,345 ms. Duration
checks use `now - pending_start >= threshold`; the boundary timestamp itself is evaluated
first, so a threshold is met at equality.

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
- The `heartbeat` flag drives three mechanisms, not only `TELEMETRY_STALE`: the stale age
  is measured from the source time of the last accepted heartbeat, the overdue hold is
  measured from the last accepted heartbeat's delivered time, and the heartbeat-gap reset
  uses the gap between consecutive accepted heartbeats. Every accepted report — including
  a transition report with `heartbeat=False` — is evidence of stage, connection, retained
  bytes, retry counters and completion for the four non-stale rules.
- A heartbeat is overdue when `now - delivered time of the last accepted heartbeat >= 5 s`
  (the policy interval) and no report was accepted this tick; only a report with
  `heartbeat=True` updates that reference. While overdue, the four non-stale rules are
  held: no finding opens, resumes, clears or refreshes and duration state stays unchanged.
  `TELEMETRY_STALE` is not held. A late heartbeat with no source gap continues the existing
  timers; a heartbeat with a source gap resets pending windows when it is accepted.
  Transition reports still act at once. Before the heartbeat is overdue, a duration may
  complete on any second.
- If telemetry is not stale, reports delivered in the same tick as a terminal report are
  evaluated first in source order under the same-tick rule; none of them is the last report,
  so none may complete an elapsed duration. The retry count rule is then applied to the
  terminal report itself before the terminal stage is handled: increments it carries are
  counted at their delivery time and can open or resume `EXCESSIVE_RETRIES`. No duration may
  complete on a terminal report and no other rule is evaluated on it. If telemetry is stale,
  the terminal report is handled directly.
- History is sorted by delivery order with source sequence as the tie-break, duplicates are
  ignored, and a snapshot with a source timestamp older than the latest accepted snapshot
  cannot replace current state or reset freshness. A higher sequence at the same source time
  is accepted, because it is not older evidence.
- Stage-specific rules use a contiguous fresh suffix of the relevant stage. Contiguity is
  judged from source timestamps: a source heartbeat cadence at the expected interval stays
  one run when delivery latency varies (for example alternating 0 s and 1 s), while a
  genuinely missing heartbeat is held by the overdue rule above. Any accepted report —
  heartbeat or transition — whose source time is more than 5 s after the previous accepted
  report resets pending windows before it is evaluated; a gap of more than 5 s between
  consecutive accepted heartbeats also resets those windows even when transition reports
  fill the interval (the heartbeat-gap reset). Pending windows include timer starts for
  stall/LOW/mismatch, low recovery, mismatch clear, and the 600 s retry quiet clock. A stale
  gap suspends other conclusions and clears their pending windows. After a gap the new run
  starts at the first report accepted after the gap, of any kind: a stage report that comes
  before the next heartbeat starts it too. Only after an open `TELEMETRY_STALE` does it start
  at the first recovery heartbeat. A stall timer begins at that report's
  delivered time, and a LOW window can use only post-gap samples (it still needs a complete
  30 s span). Mismatch and LOW timers start when a report is evaluated, at its evaluation
  time rather than its source time; after a stale recovery the non-stale rules first run
  when the second recovery heartbeat is accepted, so a mismatch timer can start at that
  heartbeat. A LOW window additionally needs 30 s of post-gap samples before any LOW timer
  can start.
- A low-throughput window is the trailing contiguous segment covering at least the
  30,000 ms policy window. If the cadence does not land exactly 30 s back (for example an
  agreed 4 s profile), the shortest segment covering at least 30 s is used. Its endpoints
  and span are measured from **source** timestamps, and its measured span is the
  denominator of the mean rate. For the low condition the retained bytes have to rise in
  **every** interval between two reports of the window; one interval without new bytes and the
  condition is not met. Sustained and recovery timers remain on delivered time.
  The recovery timer starts only at an evaluation whose complete-window mean is at least
  3 Mbps; whenever the mean is below 3 Mbps the recovery timer resets, whatever the status
  of the finding (OPEN, SUSPENDED or absent).
- Freshness and recovery consider reports with `heartbeat=True` only. A heartbeat sample is
  fresh when `now - source_sim_ms < 3 × expected heartbeat`. A transition-only report with
  `heartbeat=False` never refreshes freshness or counts toward recovery. Freshness is never
  inferred from runner events, keepalives, repainting, database writes, or receipts without
  an allowed source timestamp. While stale, a recovery heartbeat less than the expected
  interval after the previous recovery heartbeat becomes the new first recovery heartbeat;
  one more than the expected interval after it restarts the recovery sequence at that
  heartbeat. A heartbeat already at least 15 s old on arrival does not count and resets the
  sequence. A full terminal report ends staleness even when its heartbeat flag is false.
- `TELEMETRY_STALE` opens at age ≥15 s (default), or at 15 s after expected stream start if
  no heartbeat ever arrived. It clears after two consecutive accepted fresh heartbeat reports
  spaced by the expected heartbeat, or when a delivered `COMPLETED` report arrives (reason
  `VALID_TERMINAL_REPORT`). One fresh report is not called recovery. A delivered `FAILED` or
  `CANCELLED` report ends it as `ENDED_UNRESOLVED`, not as recovery. Its
  `last_report_sim_ms`, `last_reported_stage` and sample reference describe the last
  accepted report of any kind, while opening time and `age_ms` come from the last accepted
  heartbeat; the threshold text says "no heartbeat".
- For `PROGRESS_REPORTING_MISMATCH`, "continuing progress" means retained bytes rise from
  the previous accepted report of the current DOWNLOADING run; the report's throughput is
  not consulted, because it may round to 0.000 Mbps at very low speed. An evaluated report
  that does not qualify resets the pending open or resume timer, whether the finding is
  OPEN, SUSPENDED or absent. A synchronized report therefore resets a suspended occurrence's
  pending resume timer; it does not keep running toward a resume.
- As long as the transfer is not complete, an OPEN `DOWNLOAD_STALLED` or
  `NETWORK_THROUGHPUT_LOW` becomes SUSPENDED when a report says that the vehicle has left
  DOWNLOADING (reason `STAGE_` and the stage) or has lost its connection (reason
  `NETWORK_DISCONNECTED`).
- While stale, only `TELEMETRY_STALE` can open. Previously OPEN findings become SUSPENDED
  with reason `TELEMETRY_STALE`; their earlier evidence remains. No counter is treated as
  zero and no transfer claim is derived from frozen values. The suspension evidence reports
  the state at the suspension time: for `EXCESSIVE_RETRIES`, both the finding and the
  `FINDING_SUSPENDED` event carry the retry count in the trailing window that ends at the
  suspension, even when that count is no longer above threshold. `last_seen_sim_ms` does not
  advance on suspension.
- When fresh data returns, the suspended rules run again from the fresh epoch only. A rule
  can verify recovery (clear condition satisfied by fresh evidence), resume the same
  occurrence after full fresh evidence, or remain SUSPENDED as insufficient follow-up. It is
  never closed merely because messages were absent. A confirmed terminal failure closes
  every unresolved finding as `ENDED_UNRESOLVED`; that is not a recovery.
- For a rollback, unchanged-byte timing restarts at the rollback sample. Explicit
  disconnection suppresses connected-stall claims; new evidence must start after
  reconnection.
- For retries, the first accepted cumulative counter is a baseline, not evidence of
  increments; only observed increases count. An increment is not counted when its report is
  the first one accepted after `TELEMETRY_STALE` opened, or when its source time is more
  than 15 s (`telemetry_stale_after_ms`) after the previous accepted report; every other
  increment counts at its delivery time, including while telemetry is stale. After a
  telemetry-stale recovery, a counted increment requires its carrier report to have a
  source time at or after the first recovery heartbeat. The trailing 600 s window and all
  retry event times use delivery time, and the 600 s quiet clock after a telemetry-stale
  recovery starts at the delivery time of that first recovery heartbeat, not its source
  time. "Progress resumed" means retained bytes rise between two accepted reports, both
  inside the current fresh epoch and both being the report that carried the last counted
  retry or a later report in **source order** (not delivery time). Bytes from before a
  stale period are never a baseline. After any finding recovers at R, retry evidence is
  counted only from R: only increments delivered at or after R enter the trailing 600 s
  window for the next occurrence, and increments
  delivered during the cooldown are kept. Reopening requires both `now >= R + 30 s` and more
  than 5 such retries in the window; the new occurrence's `first_seen_sim_ms` is the time of
  the sixth retry after R. A suspended `EXCESSIVE_RETRIES` occurrence clears after 600 s of
  fresh quiet reports with that kind of progress; a source gap restarts the quiet clock.
- A confirmed `FAILED` report closes unresolved findings with `ENDED_UNRESOLVED`; a
  delivered `CANCELLED` report closes them the same way with reason
  `CANCELLED_TERMINAL_REPORT`, and is neither a recovery nor a confirmed failure. A terminal
  `COMPLETED` report ends telemetry staleness (reason `VALID_TERMINAL_REPORT`); it clears a
  transfer claim only when the retained byte count is the full package size, and clears a
  mismatch only when retained bytes are the full package size and the displayed and
  retained progress agree within the normal 2-point tolerance. An `EXCESSIVE_RETRIES`
  finding opened by a terminal report's retry increments is not recovered by `COMPLETED`:
  it stays OPEN and the summary is abnormal. Otherwise findings that are not cleared remain
  active and the summary is not normal. A delivered `COMPLETED` terminal report carries a
  full fresh snapshot: when it ends a stale period it starts the new fresh epoch itself, so
  `fresh_valid_samples` counts that terminal report as one sample rather than zero.

### Unexpected evaluation errors

If an unexpected exception escapes inside `evaluate` after its arguments were accepted, the
call fails with a `RuntimeError` that names the original error, and that engine instance is
permanently refused: every later `evaluate` call, including one with otherwise valid
arguments, raises `RuntimeError` with the same "unusable" message, and a new engine instance
is needed. The failed call is not rolled back, so no result from a half-applied tick is ever
returned. Input validation errors are not engine failures: a wrong argument type, a negative
evaluation time, a time that moves backwards, or an element that is not an `ObservedSnapshot`
raises `TypeError` or `ValueError` without poisoning the engine.

## Lifecycle, dedupe and cooldown

Findings are identified by code and `scope="session"` (the M1 scope). At most one OPEN or
SUSPENDED occurrence exists for a code/scope. An occurrence keeps a deterministic
`occurrence_id`, `first_seen_sim_ms`, `detected_sim_ms`, `last_seen_sim_ms`, optional
`resolved_sim_ms`, status, resolution and full `evidence_history`.

Statuses are `OPEN`, `SUSPENDED`, `RESOLVED` and `ENDED_UNRESOLVED`. `RESOLVED` always means
`RECOVERED`; `ENDED_UNRESOLVED` is distinct. Recovery is a lifecycle event, not a finding
code. After a finding recovers at R, that rule's evidence window resets to R: the next
occurrence requires both a 30 s cooldown (`now >= R + 30 s`) and the rule's full evidence
counted only from R. The cooldown gates opening only; evidence observed during it is kept,
not discarded. The new occurrence's `first_seen_sim_ms` is the start of that evidence — for
`EXCESSIVE_RETRIES`, the time of the sixth retry after R. For `DOWNLOAD_STALLED` the
unchanged-byte window starts at the last increase or R, whichever is later; for
`PROGRESS_REPORTING_MISMATCH` and `NETWORK_THROUGHPUT_LOW` the sustained timer starts at the
first qualifying evaluation after R, and a LOW window may use only post-recovery samples.
Suspended findings resume without a cooldown and keep their existing evidence; telemetry
loss has no cooldown, and a recovered `TELEMETRY_STALE` finding starts no evidence window.
Explicit terminal failures do not get this cooldown either.

Each lifecycle change creates a `DiagnosticEvent` with an `event_index`, event type, virtual
time, code, occurrence ID, status after and the evidence snapshot. Earlier evidence entries
are appended, never replaced.

`last_seen_sim_ms` is the virtual time of the last evaluation at which an OPEN finding was
still supported, or the time the finding opened. Once any report has been accepted, it
advances tick by tick while the rule remains satisfied, including ticks with no new report
(an unchanged-byte stall, a LOW window still meeting the low condition, a qualifying
mismatch, an over-threshold retry window, or `TELEMETRY_STALE` while stale and a report
exists). If no report has ever been accepted, a stale finding keeps last_seen at its opening
time. It does not advance on a tick where the rule is not supported, on a held (overdue)
tick, or while the finding is SUSPENDED; suspending a finding leaves it at the last
supported evaluation. Opening sets it to the detection time; resuming sets it to the resume
time, and recovery and `ENDED_UNRESOLVED` set it to the event time without moving it
backwards.

## Evidence and technician fields

Every finding carries: code; classification; severity; evidence grade; sample references;
compared values; threshold text; virtual detection time; first-seen and last-seen times;
status; policy version and hash; a concrete suggested next check; and a bounded uncertainty
statement. Compared values use strings for non-integer decimals and contain no fabricated
confidence or percent score.

### The reports that a finding names

`sample_refs` names at most `evidence_sample_limit` (16) delivered reports. They are chosen so
that a reader can work the rule out again from them and the time of the entry, without any other
report. This holds for the opening, for going on after a suspension, for the recovery, and for the
present support of an open finding:

| Rule | Always among the named reports |
|---|---|
| DOWNLOAD_STALLED | the last report before the bytes stood still (the baseline), the first with the same bytes, the newest |
| NETWORK_THROUGHPUT_LOW | reports one complete window apart, from the newest back to the baseline of the first window, so that every moment of the required time lies in a shown window |
| PROGRESS_REPORTING_MISMATCH | the report before the gap, the first with it, the newest; the bytes grow from each to the next |
| EXCESSIVE_RETRIES | the report before the first counted retry and the reports in which the counter rose, as many as fit; where a counter falls, single steps |
| TELEMETRY_STALE | the last accepted report; for the recovery the consecutive heartbeats that ended the silence |
| VERIFICATION_FAILED, and every end by a final report | that report |
| recoveries | the time without the condition from its first to its newest report; for retries also two reports that show new bytes |

What room is left goes to other reports, spread over the time between. Four rules limit the choice:

- Nothing from before the last recovery of the same rule, except the report that was in force at
  that moment; nothing from behind a break that ends the window of the rule; nothing later than
  the entry.
- A baseline that was not delivered is not replaced by another report. The finding then stands on
  what there is.
- Where a window has more reports than are named, `compared_values` says so with three entries:
  `reports_in_window`, `first_report_sim_ms` and `last_report_sim_ms`. Without them every report
  of the window is named.
- After an interruption of a condition the present support shows only the time since then. The
  reports of the opening stay in the history.

For a slow download the bytes also have to rise in every interval of a window. Sixteen reports
cannot show that for more intervals than they have; all delivered reports of the session can.

The choice changes no time, value or conclusion, so the engine keeps its version number. Up to
v0.2.0-beta.2 the first and the last eight reports of the whole unbroken download were named, for a
slow download those of the last window, and for retries and the end of a silence only the newest
one. Those were often not enough, and entries of that time stay as they are. One session can
have both kinds. The entry itself tells which it is; the first line that fits decides, for an
opening, a resumption and a recovery by the rule itself:

1. It has `reports_in_window`: the present choice.
2. Reports were delivered between the first and the last named one that it does not name: the older
   choice. The present one would say so.
3. Retries, or the end of a silence: one report is the older choice, several are the present one.
4. A slow download: as many reports as `sample_count` says is the older choice, more is the present.
5. Otherwise every report from the first to the last is named. Nothing was left out, and the entry
   carries its rule with either choice.

Suspensions and ends by a final report are named as before, and so are the three reports of two
successive increases.

Returned results are read-only snapshots. `compared_values` on findings, evidence history and
events is a read-only dict (`FrozenValues`): assignment, deletion, `update`, `pop`, `clear`,
`setdefault` and `|=` raise `TypeError`, including after `model_copy`, `copy.deepcopy` and
pickle. `model_dump` in both modes still emits plain dicts, so the serialized core results do
not change.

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


## Present assessment

`DiagnosticResult.assessment` is the first matching row: a delivered FAILED final report →
ABNORMAL; no report yet or an open TELEMETRY_STALE → UNKNOWN; another open finding →
ABNORMAL; an UNAVAILABLE check, COVERAGE NO_MONITOR, or a final report while a finding was
suspended → UNKNOWN; a PENDING or NOT_COMPLETED check, or a suspended finding →
OBSERVING; a PASSED FINAL_REPORT or all three download checks PASSED → NORMAL_SUPPORTED;
everything else → UNKNOWN. It is derived only from the checks of the present tick, never
from the history again. `DiagnosticResult.checks` holds the five rules in fixed order
(TELEMETRY_STALE, EXCESSIVE_RETRIES, DOWNLOAD_STALLED, NETWORK_THROUGHPUT_LOW,
PROGRESS_REPORTING_MISMATCH) and then FINAL_REPORT or COVERAGE when they apply, each
with a result, a closed reason code and text, optional window start/required time, and the
occurrence id of a failed check. `DiagnosticResult.suspended` names suspended findings.
The summary and its grade are unchanged: the assessment is an answer beside them, not a
replacement. Every result also needs the time in which it could be observed: rate and
remaining time need a complete 30 s window since the download or the last silence, stall
needs two reports, and a finding never precedes its rule window. The published model
refuses a result that contradicts its evidence, a finding or its own assessment.
