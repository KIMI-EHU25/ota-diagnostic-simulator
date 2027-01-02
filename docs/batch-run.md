# Reproducible batch run

`scripts/run_batch.py` runs synthetic sessions one after another and checks the
observed diagnosis of each session against the expectations in its `EXPECTED` table.
It is a regression exercise over four fixed core cases, not an acceptance gate or a
performance benchmark.

## Command

After `uv sync --frozen`, from the repository root:

```bash
uv run --frozen python scripts/run_batch.py --sessions 200 --seed 1000 --output batch-out
```

| Option | Default | Meaning |
|---|---|---|
| `--sessions` | 200 | number of sessions, 1 to 999 |
| `--seed` | 1000 | seed of session 1; session `i` uses `seed + i - 1`; the last seed may not exceed 2,147,483,647 |
| `--case-offset` | 0 | 0 to 3; session `i` runs `CORE_CASES[(i - 1 + offset) % 4]` |
| `--output` | required | new directory for the results; it must not exist |

Case order without an offset is `healthy`, `actual_stall`, `stale_display`,
`missing_telemetry`, repeated. `--case-offset 1` shifts that sequence by one: session 1
runs `actual_stall` and `healthy` moves to session 4. Every case still appears once per
four sessions.

The command exits 0 and prints:

```text
200/200 sessions passed all 14 checks in ... s
passed per case: healthy 50, actual_stall 50, stale_display 50, missing_telemetry 50
sessions.csv sha256: 9d7791bdb7f7dbee2134241fd156456d923e084242909dc65acfd08db61d789b
```

`...` is the wall-clock duration and changes between runs. Recorded runs with the source of
v0.2.0-beta.2 and with `main` on 2027-01-01 exited 0 with 200/200 passing, 50 per case, 14 checks
per session, 2,800 in all, and 4 distinct report histories. Their `sessions.csv` files were
byte-identical and hashed to the value above.

Up to v0.2.0-beta.1 there were 12 checks per session, 2,400 in all, and the hash was
`9b54e59ac054167e8ef3f27e4bfaa2efe429c969255227cbf3c2910b9755faaf`. The two
checks of the assessment came with v0.2.0-beta.2. This page and the README of that release still
gave the old numbers; that was a mistake in the documents, not in the program. The SHA-256 can be checked with `shasum -a 256 batch-out/sessions.csv`
(or `sha256sum` on Linux) and is also stored in `summary.json`.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | every session passed every check |
| 1 | at least one session is `FAIL` or `ERROR`, or a batch-level check failed |
| 2 | invalid arguments or an output path that already exists or cannot be created |

Arguments are validated before anything is written. `--output` is created as a new
directory; an existing path, a file in the way, a dangling symlink or an uncreatable
directory is rejected with exit code 2, and nothing is overwritten. Batch-level
checks are uniqueness of the session vehicle IDs and an unchanged policy hash across the
run; either failure is listed under `batch_errors` in `summary.json`.

## Checkpoint and observation rules

Times in the CSV are seconds after the source time of the first report whose reported
stage is `DOWNLOADING` (t = 40 s in the four core cases). The checkpoint is 600 s after
that point. Only reports delivered at or before the checkpoint are passed to diagnostics;
the script replays those reports with a fresh diagnostic engine and compares the
replayed events with the live run's events.

- `current_*` values are `UNKNOWN` while `TELEMETRY_STALE` is open at the checkpoint;
  nothing is read from private simulator state for them.
- `checkpoint_findings` lists findings at the checkpoint as `CODE STATUS@seconds`,
  joined with `; `. `all_events` lists every diagnostic event as `CODE EVENT@seconds`,
  with the `FINDING_` prefix removed from the event type.
- `history_sha256` is the SHA-256 of `json.dumps(history, sort_keys=True)`, where
  `history` is the JSON dump of every delivered report with `vehicle_id` removed. It
  is a fingerprint, not a check against `EXPECTED`.
- An exception while running one session is recorded on that row as `ERROR` with the
  exception text in `mismatches`. The remaining sessions still run and the exit code
  is 1.

## `sessions.csv` columns

There is one row per session, in session order. The 14 columns from
`last_reported_bytes` through `all_events` are the checks compared with `EXPECTED`;
`history_sha256`, `result` and `mismatches` are not part of the 14.

| Column | Meaning |
|---|---|
| `session` | 1-based session number |
| `vehicle_id` | `SYN-VEH-NNN`, unique per session |
| `seed` | `--seed` plus session number minus 1 |
| `case` | `healthy`, `actual_stall`, `stale_display` or `missing_telemetry` |
| `last_reported_bytes` | retained bytes in the last report delivered by the checkpoint |
| `last_displayed_pct` | owner-facing progress percentage in that report, trailing zeros removed |
| `report_age_s` | checkpoint time minus the source time of that report |
| `current_bytes` | retained bytes from that report, or `UNKNOWN` when telemetry is stale |
| `current_connected` | connection flag from that report, or `UNKNOWN` when telemetry is stale |
| `current_throughput_mbps` | throughput from that report, or `UNKNOWN` when telemetry is stale |
| `checkpoint_summary` | diagnostic summary at the checkpoint |
| `checkpoint_assessment` | assessment at the checkpoint |
| `checkpoint_findings` | findings at the checkpoint as `CODE STATUS@seconds` |
| `observed_outcome` | outcome the delivered reports support by the end of the run |
| `last_report_s` | source time of the final delivered report of the whole run |
| `final_summary` | diagnostic summary after the run ends |
| `final_assessment` | assessment after the run ends |
| `all_events` | every diagnostic event of the run as `CODE EVENT@seconds` |
| `history_sha256` | fingerprint of the delivered report history, without `vehicle_id` |
| `result` | `PASS`, `FAIL`, or `ERROR` for a session that raised |
| `mismatches` | `field: expected <value>, got <value>` pairs joined with a vertical bar, or the exception text |

## Expected outcome overview

The full 14 expected values for each case are the `EXPECTED` table in
`scripts/run_batch.py`.

| Case | At the 600 s checkpoint | Observed outcome | Final summary | Events |
|---|---|---|---|---|
| `healthy` | `NORMAL_OPERATION`, no findings | `COMPLETED` | `NORMAL_OPERATION` | none |
| `actual_stall` | `DOWNLOAD_STALLED OPEN@520` | `FAILED` | `CONFIRMED_FAILURE` | opened 520, ended unresolved 700 |
| `stale_display` | `PROGRESS_REPORTING_MISMATCH OPEN@515` | `COMPLETED` | `NORMAL_OPERATION` | opened 515, recovered 695 |
| `missing_telemetry` | `TELEMETRY_STALE OPEN@415`; current state `UNKNOWN` | `UNCONFIRMED` | `INSUFFICIENT_EVIDENCE` | opened 415 |

## `summary.json`

The summary repeats the counts and adds `problems` (all non-passing rows),
`batch_errors`, `arguments`, `checkpoint_s`, `policy_hash`, `git_sha`,
`package_modified`, `sessions_csv_sha256` and `scope`. Its `volatile` object records
`started_utc`, `elapsed_s`, Python, Pydantic and platform values; these differ between
runs and are not part of the reproducibility claim. Compare `sessions.csv` bytes and
the non-volatile summary fields instead. `git_sha` and `package_modified` describe the
checkout; `package_modified` only covers tracked changes under `backend/ota_sim`.
Both are `null` if the script cannot run `git`.

## What the result does not show

- It is four fixed cases repeated one after another: 200 sessions are 50 repetitions
  of each template, not 200 different operating conditions, not random scenario
  coverage, and not evidence that different seeds produce different behaviour. The
  core cases have no jitter and the current simulator does not branch on `seed`, so
  `--seed` changes only the recorded seed values.
- It is not a concurrency, throughput or load test. Sessions are sequential in one
  process, and elapsed wall-clock time is only informational. No API, database, server,
  browser or persistence layer is involved.
- It is not a measure of accuracy on real vehicles. All vehicles, reports, timings and
  expected values are synthetic and hand-written, and the thresholds are not Tesla
  thresholds.
- It does not verify every diagnostic field. Only the 14 fields in `EXPECTED` per
  session are checked; evidence payloads, severities, thresholds, reasons and the
  completeness of the finding history are not. `history_sha256` detects that histories
  differ or changed, but having four distinct histories is not itself a correctness
  proof.
- It does not exercise the failure and error paths in the 200-session run. A wrong
  expectation, a session exception and rejected arguments are covered by the tests in
  `backend/tests/test_batch_runner.py`, not by the default command.

Output is local only: `/batch-out/` and `/batch-out-*/` are ignored by Git. Do not
commit the generated `sessions.csv` or `summary.json`.
