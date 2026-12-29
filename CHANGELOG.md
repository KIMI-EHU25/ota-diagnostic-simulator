# Changelog

All notable changes. Versions with "beta" are prereleases.

## 0.2.0-beta.2, 2026-12-29

### Added
- Pause, resume and cancel a session; seven speeds; requested and achieved speed.
- Limits for sessions, reports, events and the size of a request.
- Diagnostic assessment: each check reports its own outcome and reason; the overall assessment is abnormal, supported as normal, observing or unknown. Policy 1.1.0 with a finding for a failed verification that the vehicle reported.
- Technician interface: snapshot, reports, events, and a live event stream with resume.
- Comparison of two or three sessions at one moment; the three 50% conditions as one bundle with a common stop.
- Diagnostic reports as JSON and HTML with a content hash; delivered telemetry as CSV.
- Access to the true state of an ended session for a local evaluator with a configured token.
- Quick start and this changelog.

### Changed
- `last_event_id` in session answers is the number of the last event that a technician may see. Numbers from earlier versions must not be reused as a cursor.
- One dark theme for the demo page, without a switch.
- Database: migrations 0004 and 0005. After the migration, earlier versions cannot use the database.
- Recording format 2, with the assessment.

### Fixed
- A `start` or `resume` request whose announced body never arrived completely was carried out all the same; in one case the client was told that the request was refused. Such a request now changes nothing.
- After a gap in the reports an update could be summarized as normal too early. The new assessment stays "observing" until there is enough evidence; the older `summary` field is unchanged.

### Isolation
- In v0.2.0-beta.1 the event number exposed through the session API included both visible and hidden simulation events. Repeated observations could reveal the occurrence and approximate timing of hidden simulator activity, not its contents. The issue concerns synthetic data of local installations. Technician-facing event numbers now count only visible events, including for migrated sessions. Users relying on diagnostic isolation should upgrade and discard event cursors of earlier versions.

### Known limitations
- No live pages; one backend process for local use, without a login.
- Evaluation costs grow during very long uninterrupted downloads.
- The readiness check does not notice a missing `seed` after an update.
- A technician can still observe when a simulation ends and how long reports have been absent. Timing side channels have not been evaluated.

## 0.2.0-beta.1, 2026-12-24

### Added
- PostgreSQL storage with separate roles for owner, application and technician; migrations and seed.
- REST API for vehicles, scenarios and sessions, with start and resume.
- Persistent runner: one transaction and checkpoint per simulated second, one owner per database, recovery after a crash.
- Recorded comparison page in React and TypeScript, published as a demo.
- Reproducible batch run; hosted checks.
- MIT license, new README.

### Changed
- Policy and results of the engine are read-only.

### Fixed
- Recovery and retry rules of the engine.
- A cancelled database operation no longer keeps a task running.
- New database functions cannot be run by everybody.

### Known limitations
- Recorded demo only; no controls, no stream, no live pages.

## 0.1.0-beta.1, 2026-12-23

### Added
- Deterministic simulator with a virtual clock and injected faults.
- Rule-based diagnostic engine that sees only delivered reports; policy 1.0.0.
- 243 automated tests.

### Known limitations
- Runs in memory; no API, database or page. The cached policy could be changed by the caller.
