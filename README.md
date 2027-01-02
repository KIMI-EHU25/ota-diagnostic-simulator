# OTA Diagnostic Simulator

[![CI](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions/workflows/ci.yml) [![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**When a software update appears stuck at 50%, how do you know whether to wait, switch Wi-Fi, or ask for help?**

A simulator of vehicle software updates with a separate, rule-based diagnostic engine. It explores what can be concluded when reports are late, missing or contradict what the owner sees.

**[Open the interactive demo](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)**. It replays a recording with three synthetic vehicles; it is not live monitoring and not connected to any backend. New simulations run on your own computer, see the [quick start](docs/quick-start.md).

[![Three synthetic vehicles 600 seconds after the start of the download: two show 50%, the third last reported 50%, and each gets a different conclusion](docs/images/compare-1440.png)](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)

## Why I built this

I have seen long software updates on three Tesla vehicles of different generations: a 2020 Model 3, a 2024 Model Y and a refreshed Model 3 purchased in Mainland China in 2025.

In December 2026 I helped with an update of the refreshed Model 3. The download took approximately 90 minutes over a mobile hotspot, and for an extended period the progress indicator appeared to remain around 50%. I could not determine whether the update was still progressing, had really stalled, was busy with a step that it did not report, or whether the information was simply not reaching me.

These are personal recollections. I did not measure how long the indicator stayed there, and no data were recorded from the vehicle. The cause remains unknown, and none of this is evidence of a defect. But the uncertainty stayed with me, so I started an independent environment in which the true state is known and a diagnosis can be checked.

## Why a percentage that stands still is ambiguous

A technician sees a symptom, and different technical conditions can produce the same one. The transfer may have stopped. The transfer may go on while the display is behind. Or no new report arrives, and the last known number is simply old. **What can be concluded from incomplete information, and when is "unknown" the correct answer?**

A real vehicle cannot settle this from the outside, because its true state is hidden. In the simulator the true state is known but kept away from the diagnostic engine. The engine receives only the reports that were delivered, and its conclusions can be compared with the truth.

## Three synthetic vehicle conditions

Three vehicles appear to be stuck at 50% during a software update. They are controlled test cases and do not represent the three real vehicles. The same moment for all three, 600 s after the start of the download:

| Condition | What the delivered evidence shows | Conclusion |
|---|---|---|
| Transfer stall | Fresh reports, connected, 0 Mbps, no new byte since t = 400 s | **Transfer stall detected.** No download progress was reported during the observation window. The underlying cause remains unknown. The page calls this "Download stalled" |
| Display behind the download | 75% received while the owner still sees 50% | **Display behind the download** |
| Missing telemetry | The last report is 200 s old | **Unknown**: no current reports |

## Recorded demo and live backend

| | Public demo | Simulation backend |
|---|---|---|
| What it is | a web page that replays recorded output of the engine | a program that simulates sessions now, with a database |
| Where it runs | [in the browser](https://kimi-ehu25.github.io/ota-diagnostic-simulator/), nothing to install | only on your own computer |
| What you can do | play, pause and move through one recording | start, pause, resume and cancel sessions, change their speed, compare them, follow them live, export reports |
| How you use it | with the mouse | with live pages on the same computer: an overview, the history, a lab that chooses what is simulated, the three conditions, and one vehicle in detail; everything through a REST API |
| Data | synthetic | synthetic |

**The public demo is recorded.** It is not connected to the backend or to a vehicle. The live pages run only on your own computer.

## What is implemented

- **Diagnosis from evidence.** Each finding names its rule, its values, since when the evidence exists, when it was confirmed, what it cannot tell, and the next check. No finding names a root cause.
- **"Nothing found" is not "normal".** Each diagnostic check reports its outcome and supporting reason. The overall assessment distinguishes abnormal behavior, supported normal operation, ongoing observation and insufficient evidence.
- **Sessions you can control.** Start, pause, resume and cancel; seven speeds. Concurrent session commands are serialized to preserve valid state transitions and consistent session history.
- **Recovery.** Each simulated second is one database transaction with a checkpoint. After a restart of the backend, interrupted sessions stay paused until somebody resumes them from their last committed second.
- **An interface for technicians.** Snapshot, history and a live event stream. Clients can reconnect with a valid event cursor and get the committed events after it in order; they must handle duplicates.
- **One vehicle in detail.** Every value with its age or as unknown, the four charts on one virtual axis with one cursor, each finding with the reports it stands on, a filtered event log, and the policy of the session. The page only looks: it sends no command.
- **Overview, history and lab.** All sessions in numbers, each share and duration with the number of sessions behind it, and "no data" instead of a zero. The lab chooses preset, vehicle, version, seed and speed and shows before the start what will happen. The technician's pages get the ID of the session and nothing else from it.
- **The truth beside the diagnosis.** When a session has ended, a person with the evaluator's token sees what really happened beside what the engine said, and what it could not know.
- **Comparison and reports.** Two or three sessions at one moment; the three 50% conditions as one bundle that stops at a common point; a report as JSON or HTML whose timeline is checked against the stored visible events; delivered telemetry as CSV.

## Architecture and information boundaries

```mermaid
flowchart LR
    T[Simulator<br/>true state, injected faults] -->|only delivered reports| O[Observed reports]
    O --> E[Diagnostic engine<br/>evidence windows]
    Y[Policy, versioned] --> E
    C[Virtual time] --> E
    E --> F[Findings and assessment]
    T --> R[(PostgreSQL<br/>one transaction per second)]
    O --> R
    F --> R
    R -->|restricted views| A[REST API and event stream]
    R -. recorded export .-> P[Demo page, recorded]
    A --> L[Live page<br/>on your own computer]
```
Dashed line: the demo page shows a recording.

- The engine cannot reach the injected fault, the scenario name or the true state. Tests enforce this.
- Owner, application and technician have separate PostgreSQL roles. The technician role reads only views that leave out hidden state and hidden events.
- Events have public numbers that count only what a technician may see.
- Through the evaluation API, ground truth is available only after a session ends and requires a configured evaluator token.
- A technician can still observe when a simulation ends and how long reports have been absent. Resource limits may also reveal an upper bound on hidden activity. Timing side channels have not been evaluated.

One process, Python 3.12, FastAPI, SQLAlchemy and PostgreSQL 16; React, TypeScript and Vite for the page. The rules are deterministic on purpose: there are no real data to learn from. More: [architecture](docs/architecture.md).

## Quick start

| I want to | How |
|---|---|
| see the demo | [open it](https://kimi-ehu25.github.io/ota-diagnostic-simulator/), nothing to install |
| run the demo page locally | Node 22.24.0, then `./scripts/demo.sh` |
| run simulations, compare the three conditions live | CPython 3.12.13, uv 0.12.3, PostgreSQL 16: [step by step](docs/quick-start.md) |
| use the live pages: overview, demo scenario, three conditions, lab | source on `main`, not in v0.2.0-beta.2: start the backend, then [four commands](docs/quick-start.md#i-the-live-pages) |
| run everything in containers | source on `main`, not in v0.2.0-beta.2: `docker compose up --build`, then open `http://localhost:5173`: [containers](docs/containers.md) |
| look at the API | start the backend, open `http://localhost:8000/docs`; machine-readable: `/openapi.json` |
| run the tests | `uv sync --frozen`, then `./scripts/check-m1.sh` (no database) or `./scripts/check.sh` (complete, with its own temporary PostgreSQL) |
| update from an earlier version | back up first, get the source of the new release, then `migrate` and `seed`: [step by step](docs/quick-start.md#h-update-from-v020-beta1) |

Run **one** backend process. A second one does not start its own simulations; one owner per database is part of the design. Default limits: 10 running and 1,000 stored sessions; 20,000 reports and 100,000 events per session, which can end a running session; 64 KiB per request; 32 open streams.

## Testing and evaluation

[Hosted CI](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions) runs the backend, migration, recording, browser and container tests for each push to `main` and for pull requests. A push with several commits is tested at its last commit, so not every commit in the history has its own run. For v0.2.0-beta.2: 918 backend tests, 37 unit and 18 browser tests for the page. Combined backend line coverage was between 91% and 92%, excluding the separate process-level test job; it varies slightly from run to run. The source on `main`, after this release: 1,042 backend tests, 534 unit tests for the pages, 20 browser tests for the recorded page, 122 for the live pages with a real backend and its own database, and a check that starts the containers from a clean copy. Recovery is tested with server processes that are really killed and a database that is really stopped. The [test matrix](docs/test-matrix.md) shows which test covers which requirement.

Executed 200 deterministic regression sessions across four predefined OTA scenarios, validating 2,800 expected conditions. Each scenario runs 50 times with identical results; this is a regression test, not 200 operating conditions and not a concurrency test. It shows that results can be reproduced, not how accurate a diagnosis would be. See [docs/batch-run.md](docs/batch-run.md).

## Engineering case studies

Three problems found while building this, each with the assumption that proved incorrect, the correction and what remains open:

- **[A number that said too much](docs/case-studies/event-numbering.md).** Hidden events were filtered out, but the event number still showed when something hidden happened.
- **[Refused, and carried out all the same](docs/case-studies/incomplete-requests.md).** A request was answered with 400 although its command had been stored.
- **["Nothing found" is not "normal"](docs/case-studies/nothing-found-is-not-normal.md).** A rule can be silent for four reasons, and only one of them supports "normal".

[Each page](docs/case-studies/README.md) separates tests that anybody can run from this repository from private review experiments that cannot be repeated from it.

## Limitations

- Everything is synthetic, and the thresholds are design choices. Nothing here measures real vehicles, networks or technicians, and diagnostic accuracy has not been measured.
- The demo is a recording. The live pages run only on your own computer.
- One window of a browser has the live connection. Another window says so, marks its values as not current and offers to continue there.
- For local use: no login, one process, not tested at production scale.
- Legitimate local processing may satisfy the transfer-stall rule when the reported stage and telemetry do not distinguish it from a stalled download.
- Evaluation costs grow during very long uninterrupted downloads.
- v0.2.0-beta.2 does not notice a `seed` step that was forgotten after an update; creating a session then answers 500. The source on `main` answers 503 and names the step.
- This release requires no external hardware. End-to-end integration with an ESP32-S3 or a real vehicle has not been validated.
- Both pages are tested in Chromium only.

## Next steps

1. A usability check with people who see the pages for the first time.
2. Hardware experiments with an ESP32-S3 board: first the message protocol with a software stand-in, then a real download with telemetry, then a firmware update with recovery on this board.

## Related work

- [Mender](https://docs.mender.io/overview/deployment) shows which deployment state a device reported. This project asks what to conclude when that report is late, missing or contradicted.
- [Uptane](https://uptane.org/docs/latest/standard/uptane-standard) is a standard for secure vehicle updates. It protects what is installed; this project looks at what can be known while an update is under way.
- The AUTOSAR specification for [fault memory in control units (DEM)](https://www.autosar.org/fileadmin/standards/R21-11/CP/AUTOSAR_SWS_DiagnosticEventManager.pdf) separates "failed" from "test not completed", a distinction this engine also makes.

Long updates can be normal: an [older Model 3 owner's manual](https://www.manualslib.com/manual/1339330/Tesla-Model-3.html?page=102) mentions up to three hours. The project implements none of these systems and claims no conformity.

## Documentation

[Quick start](docs/quick-start.md) · [architecture](docs/architecture.md) · [diagnostic policy](docs/diagnostic-policy.md) · [database](docs/database.md) · [runner recovery](docs/runner-recovery.md) · [state machine](docs/state-machine.md) · [clock and tick](docs/clock-and-tick.md) · [pages](docs/frontend.md) · [containers](docs/containers.md) · [test matrix](docs/test-matrix.md) · [batch run](docs/batch-run.md) · [case studies](docs/case-studies/README.md) · [changelog](CHANGELOG.md)

## License and disclaimer

[MIT](LICENSE) for the original code of this project. Third-party packages keep their own licenses and are not part of this repository; `backend/migrations/script.py.mako` follows the template of Alembic (MIT). The license gives no right to use the names of manufacturers.

This is an independent educational project. It is not a Tesla product and not affiliated with Tesla, and it uses no proprietary Tesla data. All vehicles, identifiers, versions, telemetry and outcomes in this repository are synthetic. It does not control any vehicle and contains no real credentials, VINs or private data.
