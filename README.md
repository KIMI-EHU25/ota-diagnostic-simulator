# OTA Diagnostic Simulator

A deterministic simulator of vehicle software updates with an isolated, rule-based diagnostic engine. It explores what can be concluded when reports are late, missing or contradict what the owner sees.

**[Open the interactive demo](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)** — a replay of recorded engine output with synthetic vehicles, not live monitoring.

## Why I built this

I have seen long software updates on three Tesla vehicles of different generations: a 2020 Model 3, a 2024 Model Y and a refreshed Model 3 purchased in Mainland China in 2025.

In December 2026 I helped troubleshoot an update on the refreshed Model 3. The download took approximately 90 minutes over a mobile hotspot, and for an extended period the progress indicator appeared to remain around 50%. I could not determine whether the update was still progressing, had really stalled, was busy with a step that it did not report, or whether the information was simply not reaching me.

These are personal recollections. I did not measure how long the indicator stayed there, and no data were recorded from the vehicle. The cause remains unknown, and none of this is evidence of a defect. The country only says where the car was bought. But the uncertainty stayed with me, so I started an independent environment in which the true state is known and a diagnosis can be checked.

## The engineering problem

A technician sees a symptom, and different technical conditions can produce the same one. **What can be concluded from incomplete information, and when is "unknown" the correct answer?**

A real vehicle cannot settle this from the outside, because its true state is hidden. In the simulator the true state is known but kept away from the diagnostic engine. The engine receives only the reports that were delivered, and its conclusions can be compared with the truth.

## Three synthetic vehicle conditions

Three vehicles appear to be stuck at 50% during a software update. They are controlled test cases and do not represent the three real vehicles.

| Condition | What the delivered evidence shows | What the page concludes |
|---|---|---|
| Transfer stall | Fresh reports, connected, 0 Mbps, no new byte since t = 400 s | **Download stalled** |
| Display behind the download | 75% received while the owner still sees 50% | **Display behind the download** |
| Missing telemetry | The last report is 200 s old | **No current reports**: the present state is unknown |

[![Recorded comparison page at t = 600 s](docs/images/compare-1440.png)](https://kimi-ehu25.github.io/ota-diagnostic-simulator/)

## Engineering contributions

- **Diagnosis without hidden knowledge.** The engine cannot reach the injected fault, the scenario name or the true state. Tests enforce this.
- **Evidence over time.** Each finding names its rule, its values, since when the evidence exists, when it was confirmed, what it cannot tell, and the next check. No finding names a root cause.
- **Unknown is a result.** A value that is no longer current is shown as "Unknown" with its last known value and time, never as zero.
- **Isolation in the database.** Owner, application and technician have separate PostgreSQL roles. The technician role can read views only.
- **Recovery without duplicates.** Each simulated second is stored in one transaction with a checkpoint. After a crash a session waits as "paused by restart" and continues from the same second.
- **A replay that can be reproduced.** The public recording comes from the real engine and is checked byte for byte in CI. It contains nothing about the injected fault and nothing later than the displayed position.

## Architecture and implementation

```
simulation            observation              diagnostics              storage and API
true state, faults →  delivered reports only → findings, uncertainty →  PostgreSQL, REST
```

One process, Python 3.12, FastAPI, SQLAlchemy and PostgreSQL 16; React, TypeScript and Vite for the page, with small SVG charts and no component library. The rules are deterministic on purpose: there are no real data to learn from.

## Testing and validation

[Hosted CI](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/actions) runs the backend, migration, recording and browser tests for every commit on `main`. Recovery is tested with server processes that are really killed and a database that is really stopped. The [test matrix](docs/test-matrix.md) shows which test covers which requirement.

Executed 200 deterministic regression sessions across four predefined OTA scenarios, validating 2,400 expected conditions. Each scenario runs 50 times with identical results; this is a regression test, not 200 operating conditions and not a concurrency test. See [docs/batch-run.md](docs/batch-run.md).

## Quick start

The recorded page, with Node 22.24.0:

```bash
./scripts/demo.sh
```

All checks, with CPython 3.12.13, uv 0.12.3 and PostgreSQL 16.14 ([toolchain](docs/toolchain.md)):

```bash
uv sync --frozen
./scripts/check-m1.sh     # tests that need no database
./scripts/check.sh        # complete backend suite with a temporary PostgreSQL
cd frontend && npm ci
npm run lint && npm run format:check && npm run typecheck && npm test && npm run build
npx playwright install chromium && npm run playwright
```

To run simulations locally: prepare PostgreSQL as described in [docs/database.md](docs/database.md), start **one** Uvicorn worker, create a session with `POST /api/v1/sessions` and start it with `POST /api/v1/sessions/{id}/start`. A session can be paused, resumed and cancelled, and its speed can be changed while it runs; `/docs` on the running backend lists the commands. What to do after a crash: [docs/runner-recovery.md](docs/runner-recovery.md).

## Limitations

- **The public demo is recorded.** It is not connected to the backend, a vehicle or a network. Simulations run only on a local installation, started through the REST API; there is no page for them yet.
- Not available yet: live stream, further pages, hardware.
- After a gap in the reports the engine can summarize an update as normal before it has enough new evidence. The page says "No abnormality confirmed" instead.
- The model has no step in which a vehicle still says "downloading" while it processes data that has already arrived. Such a phase would be reported as a stall.
- The technician view is not suitable yet for blind evaluations.
- Everything is synthetic, and the thresholds are design choices. Nothing here measures real vehicles, networks or technicians. Automated page tests use Chromium only.

## Related work

- [Mender](https://docs.mender.io/overview/deployment) shows which deployment state a device reported. This project asks what to conclude when that report is late, missing or contradicted.
- [Uptane](https://uptane.org/docs/latest/standard/uptane-standard) is a standard for secure vehicle updates. It protects what is installed; this project looks at what can be known while an update is under way.
- The AUTOSAR specification for [fault memory in control units (DEM)](https://www.autosar.org/fileadmin/standards/R21-11/CP/AUTOSAR_SWS_DiagnosticEventManager.pdf) separates "failed" from "test not completed". The engine does not make this distinction yet; it is planned.

Long updates can be normal: an [older Model 3 owner's manual](https://www.manualslib.com/manual/1339330/Tesla-Model-3.html?page=102) mentions up to three hours. The project implements none of these systems and claims no conformity.

## Documentation

[Architecture](docs/architecture.md) · [diagnostic policy](docs/diagnostic-policy.md) · [clock and tick](docs/clock-and-tick.md) · [state machine](docs/state-machine.md) · [database](docs/database.md) · [comparison page](docs/frontend.md) · [runner recovery](docs/runner-recovery.md)

## License and disclaimer

[MIT](LICENSE) for the original code of this project. Third-party packages keep their own licenses and are not part of this repository; `backend/migrations/script.py.mako` follows the template of Alembic (MIT). The license gives no right to use the names of manufacturers.

This is an independent educational project. It is not a Tesla product and not affiliated with Tesla, and it uses no proprietary Tesla data. All vehicles, identifiers, versions, telemetry and outcomes in this repository are synthetic. It does not control any vehicle and contains no real credentials, VINs or private data.
