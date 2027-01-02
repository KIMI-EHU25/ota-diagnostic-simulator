# Recorded comparison page

The page is a replay of recorded diagnostic engine output. It reads committed JSON, has no
network dependency other than loading its own files, and does not call the API. Its purpose
is to make one point visible: three vehicles can all show about 50% while the delivered
evidence supports three different conclusions.

This page prepares future work on ISO-06, DEM-03 to DEM-05, DEM-07 to DEM-09 and UX-03. It
does not claim any P0 acceptance ID.

## Folder architecture

```
frontend/src/
  contracts/      technician-view names and shapes, Recording shape, Reading<T>
  source/         ComparisonSource interface and source state
    recorded/     loads part-1/part-2 and reveals only data at or before the position
  playback/       virtual clock (real elapsed x speed) and position/step helpers
  diagnosis/      finding code -> title, tint, key evidence and wording; conclusion
  format/         numbers, units, virtual times, readable compared values
  components/     presentation: matrix, progress bar, trace chart, status icon, dock
  pages/          ComparisonPage (subscription, order, rules expansion) + headline
  main.tsx        the only place that chooses a concrete source
```

`eslint.config.mjs` carries a custom `architecture/boundaries` rule. It resolves relative,
`@/` and `/src/` imports and rejects the forbidden edges:

| Layer | Must not import |
|---|---|
| `contracts/` | any other app layer |
| `format/` | any other app layer |
| `diagnosis/` | `source/`, `playback/`, `components/`, `pages/`, vehicle/scenario names |
| `source/` | `diagnosis/`, `components/`, `pages/` |
| `playback/` | `diagnosis/`, `components/`, `pages/` |
| `components/`, `pages/` | `playback/`, `source/recorded/`, JSON, anything outside `src/` |
| `source/recorded/` | may be imported only by `src/main.tsx` and `src/source/**` |

`npm run lint` runs this rule. A small direct-import test of the boundary can be run with
the configuration; the architecture is also exercised by the second-source unit test.

## Data flow

1. `scripts/export_demo.py` runs the real deterministic engine for the stall,
   stale-display and missing-telemetry cases and writes `frontend/public/recording/part-1.json`
   (t = 0..600 s) and `part-2.json` (t = 605..1055 s) as canonical compact JSON with a
   trailing newline.
2. `source/recorded/source.ts` loads part 1 at startup and opens at t = 600 s, paused. It
   constructs data only through `projectRecording(part1, part2?, positionMs)`.
3. `projectRecording` merges catalog/text tables and returns one `VehicleAtPosition` per
   vehicle: delivered reports up to the position, the latest report, the engine result at
   the last 5 s step at or before the position, findings with evidence history, and the
   observed outcome only when it is known. At or before t = 600 s, part 2 is not part of
   the projected world even if it was previously loaded.
4. `diagnosis.assessVehicle` reads only that projection. It decides current versus unknown
   from the engine's finding/summary (not a browser threshold), builds `Reading<T>` values,
   maps finding code to title/tint/key evidence/wording, and forms the conclusion.
5. `pages/ComparisonPage` subscribes to the source with `useSyncExternalStore`, offers only
   the capabilities the source advertises, reorders columns locally, and renders
   `components/MatrixTable` with small SVG charts.

### Recording vocabulary

The recording uses the technician-view field names and units:

- `vehicles`: `synthetic_code`, `profile`, `starting_version`, `target_version`,
  `package_size_bytes`; fixed neutral/order-independent content order.
- `reports`: the `telemetry_samples` projection plus `synthetic_code` (delivered reports
  only; 5 s cadence; `delivered_sim_ms <= t0_sim_ms + position`).
- `steps`: one entry per 5 s, `t`, `sim_ms`, and three results aligned with `vehicles`;
  each result is `summary`, `summary_detail`, `summary_evidence_grade`,
  `fresh_valid_samples` and current `findings` with compared values.
- `findings`: occurrence catalog with threshold, suggested next check and uncertainty text
  ids; `texts` is a global string table so unchanged prose is stored once.
- `events`: diagnostic lifecycle evidence (`FINDING_OPENED`, `FINDING_RECOVERED`, ...).
- `end` exists only in part 2: the observed outcome map (`COMPLETED`/`FAILED`/`UNCONFIRMED`)
  and the end time. Part 1 has no end, outcome, total length or pointer to part 2.

`t` counts from the first delivered `DOWNLOADING` report (`t0_sim_ms = 40000`). Engine
`*_sim_ms` values stay absolute simulation milliseconds; the page converts them with
`(sim - t0_sim_ms) / 1000`. Decimal engine quantities remain strings (`"50.000"`), bytes
and counters are integers, and `Node`/browser formatting only happens in `format/`.

The split is a release boundary, not a data trick. At t = 600 s the browser has only
`part-1.json`; it requests `part-2.json` when playback continues at or past 600 s (Play at
the barrier, a tick that lands exactly on the barrier, a seek past it or End). Resting at
600 s requests nothing. Going back to 600 s or 400 s removes the later part from the
projection (and the recorded source drops its cached copy), so the page is identical to a
fresh one opened at that checkpoint. A failed part-2 request keeps the last table on screen
and shows a working `Try again`; a failed part 1 shows the loading-error state with `Try
again`.

### Current versus unknown

`Reading<T>` is one of:

```ts
{ state: 'current', value: T, at_sim_ms: number }
{ state: 'unknown', last: { value: T, at_sim_ms: number } | null }
```

A `TELEMETRY_STALE` finding (or an insufficient-evidence summary) makes the current
throughput, received progress, owner display and last reported stage unknown. Those cells
show **Unknown now** with the last known value and its time, with hatching; they never show
0, a dash or an empty cell. A real 0 Mbps while data are current is shown as `0 Mbps`.
Report age is shown as of the engine result being displayed (the 5 s step at or before the
position); a terminal report shows `Final report` at its time. At a position between two
steps the page states the result time (`Engine result at t = … s`), and the age, rule row
and caption all use that same result time. The chart stops at the last delivered point and
hatches the unknown period instead of drawing through it. The replay sentence and the
`Recorded replay` mark are in a sticky header and stay in view at every scroll position. Conclusions prefer a delivered terminal
outcome; a recording that ends without one is `Unconfirmed`, neither success nor failure.

The key-evidence cell is chosen by finding code in `diagnosis/`:
`DOWNLOAD_STALLED` → throughput, `PROGRESS_REPORTING_MISMATCH` → received progress,
`TELEMETRY_STALE` → report age. A failed or completed outcome marks the last reported row;
an unconfirmed outcome marks report age. An unseen finding code falls back to the engine's
threshold text and a human-readable code, never a vehicle-specific guess.

## Adding a live adapter: the live page and other sources

The live page (`frontend/live.html`, `src/live-main.tsx`) is a build of its own and runs
only on your own computer: see [the quick start](quick-start.md#i-the-live-pages). The published
page contains the recording and no live source. Both use the same `ComparisonPage`. The live
source in `frontend/src/source/live/` implements the same `ComparisonSource` as the recording.
A source publishes `SourceState`:

- `status`: `loading` | `error` | `ready` (with a safe `error` string);
- `positionMs`, `timeOriginSimMs`, `paused`, `ended`, `speed`, `axisMaxMs`;
- `vehicles`: projections with the same technician-view fields and `Reading` rules;
- `capabilities`: `seek`, `speeds`, `restart`, and `checkpoints` (only supported controls
  are rendered);
- `provenance`: policy version/hash and engine version, or `null`.

It implements `subscribe`, `getState`, `play`, `pause`, `seek`, `seekToEnd`, `setSpeed`,
`restart`, `retry` and `dispose`. The live source translates technician API snapshots
and events into these projections, uses the server's reported freshness and result rather than a
browser threshold, and never fetches ground truth. One window of a browser has the three event
streams of a run; the others say so. The
invented-source test (`frontend/tests/fixtures/inventedSource.ts` +
`frontend/tests/inventedSource.test.tsx`) proves the page already runs on another source
with other vehicle codes, one report at a time, no seek, no speed choices and an
interruption with recovery.

## Three documents: technician, lab and evaluation

The live build has three HTML files with a start file each: `live.html` (the technician, everything
described above), `lab.html` (`src/lab/`) and `evaluation.html` (`src/evaluation/`). The lab chooses
what is simulated and the evaluation knows the truth, so neither may reach the technician.
`/` leads to `live.html`.

What all three share is neutral: `src/format/`, `src/styles.css`, `src/source/live/ask.ts` and
`src/frame/` (head, notice and links; one pattern each for loading, empty, no connection and error).
Each document has one style sheet of its own that imports the shared ones. The comparison page also
belongs to the published recorded page, which has no links. `import.meta.env.LIVE_DOCUMENT` is set
only in the live build and chooses the head there.

Links between documents are ordinary links; inside the technician's document the view changes
without a new page. The head has: for the technician Overview, History (`?view=history`) and Lab, for
the lab and the evaluation Overview. The technician has no link to the evaluation.

| What is kept apart | Checked by |
|---|---|
| Imports: no document imports from another one, in any form, also not in a style sheet | the rule `architecture/boundaries` in `eslint.config.mjs`, `tests/contexts-imports.test.ts` |
| Built files: every file a document can load, shared pieces included, has no route and no code of another one, and no service worker, shared worker or IndexedDB | `tests/contexts-build.test.ts` with `tests/support/contexts.ts` |
| Requests: everything that leaves the browser is in the list of its document | `e2e-live/contexts.spec.ts` with `e2e-live/support/requests.ts`, the only place of the list |
| From the lab to the technician goes the session ID in the address and nothing else | `e2e-live/contexts.spec.ts` and `e2e-live/evaluation.spec.ts` with `e2e-live/support/handover.ts` |

Each of these tests also plants the breach it looks for and must find it. `watched()` in
`requests.ts` opens a browser window whose traffic goes through a proxy of the test, so that it sees
streams, downloads, beacons and workers as well.

### The lab

`lab.html` has the four core presets (the recovery variant is an option of the fourth), seed,
vehicle, target version and speed. `inputs.ts` checks as the API does; the API has the last word,
and `words.ts` says its refusals in words. The preview (`preview.ts`) is worked out from the settings
of the preset and sends nothing but GET. `lab.html?session=ID` controls one session: it reads the
state of the server twice a second while it runs, starts nothing by itself, and says beside each
disabled command why it is not possible. The evaluation is linked here and in
the list of sessions only, when a session has ended.

Below the preview stand the stored sessions (`Sessions.tsx`), ten at first and more on request, each
with the way to its control; a launched demo is reached there as well. The list reads when the page
is opened, when it is shown again and on "Read again", never by itself, and it names no preset,
because the server does not say it there.

`lab.html?launch=CODE` is "Launch Demo Scenario": one vehicle with this code, one session (preset A,
seed 42, 60x), started, and then the page of the vehicle in its place. `make.ts` holds the rule that
one wish makes one session:

- A session of that code is the wanted one, so it reads first. That covers a second window, a reload
  and "Try again".
- An answer that did not come is never taken for a failure. It reads for ten seconds and sends again
  only then. The backend ends such a request after five seconds, so it cannot be at work any more
  (see [database.md](database.md#a-committed-create-whose-response-cannot-be-read)). This is the wait
  you can see after a broken connection or a reload in the middle.
- A Web Lock lets one window of the browser make sessions at a time.
- When the browser shows the address again because of Back or Forward, nothing starts until the
  person presses the button.

### The evaluation

`evaluation.html?session=ID` shows the truth of an ended session beside what the engine said, and
names what the engine could not know. It needs the token that the backend was started with
(`OTA_EVALUATOR_TOKEN`). The token is read out of its field, sent in one header and kept nowhere, so
it is typed again for each look. The server gives the same answer for a wrong token and for none set
up, and the page therefore names both. Leaving the page clears everything on it, before the browser can
put it away, and a page that comes back out of the browser's memory asks again.

## Overview and history

`live.html` without a parameter is the overview (`pages/OverviewPage.tsx`), `?view=history` the
list of all sessions (`pages/HistoryPage.tsx`), 25 on a page, and `&cursor=C` one of its pages.

- `source/live/reading.ts` reads for both. It keeps the last answer with the time it is from, and
  the reason when the newest try brought nothing. It asks again when the window is shown, every
  5 s while a session runs, nobody answers or the database is away (503), and never in a hidden
  window. Any other refusal waits for the person.
- An old answer stays on the page and says how old it is. It is never shown as if it were from now.
- "No data" stands where there is nothing to divide by or to measure; a real zero is a number.
- "Launch Demo Scenario" is an ordinary link to the lab with a neutral vehicle code. Two clicks
  within a second are one press and have the same code; afterwards the link has a new one.
- The server pages forward only. "Newer" is there when this window has come through the page
  before; "Newest" always is.
- A duration in a list counts from the start of the simulation, as the session has it. The
  durations of the overview count from the first report of the download.

## The page of one vehicle

`live.html?session=ID` shows one session in detail; `&run=ID,ID,ID` beside it is the way back to
its comparison. The head of each column in the live comparison links to it. It uses the same live
source as the comparison, opened with `sessionId`: one stream, the same rule for the windows of
a browser, the same words and the same assessment code (`components/Conclusion.tsx`,
`diagnosis/`). It has no control that sends a command.

Four kinds of statements stand under their own headings: what the reports say, what the engine
concludes, what is not known, and the next check. A value has one of four states from the server:
`CURRENT` (a measured zero is a value), `UNKNOWN` with the last value and its time,
`NOT_REPORTED` and `NOT_APPLICABLE`. They differ in word, sign and frame. The policy table is made
from `policy.parameters` of the answer; `diagnosis/detail.ts` has words for the settings and no
number.

`source/live/history.ts` keeps the run in a limited space: at most 1,200 reports and 500 lines of
the log. With more reports it leaves some out and counts them. These stay: the smallest and the
largest value of each curve, both edges of each gap, the first report of each stage, the reports a
finding refers to and the newest 250; the rest goes to the local extremes and then evenly. A point
is always a delivered report, never a mean. The reports a finding stands on are kept beside the
points, complete; one that has passed already is read from `GET /events`.

The four charts (`components/HistoryCharts.tsx`) have one axis and one cursor, by pointer or keys
(it is a slider for assistive technology). The cursor names what was reported in its virtual
second, and otherwise says that there was no report and how old the last one was, or that this
page does not keep every report there. No line crosses a gap, a missing value is not a zero, and
nothing is drawn after the last delivered report. The same data stand in a table.

The live comparison keeps the newest 1,200 events only and says so under the chart when its
beginning is missing. While some vehicles stand at the shared stop and others have not reached it,
Play brings only the others on; "Go on without it" is the way out when one never arrives.

## Regenerating and checking the recording

```bash
uv run --frozen python scripts/export_demo.py            # writes both parts
uv run --frozen python scripts/export_demo.py --check    # regenerates in memory and compares bytes
uv run --frozen pytest backend/tests/test_export_demo.py backend/tests/test_export_recording.py
```

The export is deterministic: two runs, seed or case-label changes and vehicle-id changes
give identical bytes. It has no database or network dependency. Never hand-edit the JSON
under `frontend/public/recording/`; regenerate it and run `--check`. The exporter tests
also prove that the allowlist contains no scenario/seed/fault/true-state/private fields and
that part 1 has no value after t = 600 s.

## Local start, screenshots and tests

```bash
./scripts/demo.sh                    # checks Node 22, npm ci, build, serves 127.0.0.1 only
cd frontend
npm run screenshots                  # real screenshots of the built page -> docs/images/
npm test                             # Vitest, Node (no DOM shim)
npm run playwright                   # built files under /ota-demo/, Chromium
```

`scripts/demo.sh` uses `frontend/e2e/support/serve-built.mjs`, a static server with no SPA
fallback and a `/ota-demo/` subpath; the Vite build uses `base: './'`, so the same `dist/`
works from any subdirectory of a static host. `npm run screenshots` is a separate
Playwright configuration and writes only the two files `docs/images/compare-{1440,390}.png`. Scrolled and pressed views are written to the ignored `test-results/screenshots-extra/`
folder for manual inspection; the normal browser test run never writes them.

Current browser coverage: barrier conclusions and exact values, t = 400 s equality and no
finding, no part-2 request before the barrier, end outcomes, back-to-barrier equality,
all six orderings, every control, full play from the barrier to the end, loading/error
states with recovery, a keyboard-only path, both viewport geometries, and the unchanged
smoke test for a subpath and same-origin requests. Limits: no cross-browser run (Chromium
only), no live data, no hardware, no measured technician performance, and no P0 ID claim.

## Published copy

https://kimi-ehu25.github.io/ota-diagnostic-simulator/ serves the built files of commit `1f90d4d`. They are the only content of the `gh-pages`
branch, together with `THIRD_PARTY_LICENSES.txt`, because the build removes license comments
from the bundled libraries. The page needs no backend and contacts no other host. A new
version is built from an accepted commit in a clean checkout and replaces the files on that
branch; nothing is deployed automatically.


## Present assessment on the recorded page

The page shows the engine's present assessment and fixed-order checks; it calculates no
rule, window or forecast of its own and never says "seconds until". The card is one of the
finding(s), "Progress confirmed by current evidence", "No abnormality confirmed. Still
checking: …" or "Present state unknown" with the reason. A finding shows both times
("since t = … s, confirmed at t = … s"); an earlier finding stays visible beside an
uncertain present ("… confirmed at t = … s. Not confirmed at present."); the checks are a
short list with a word for each result (not a colour alone); NOT_APPLICABLE and UNAVAILABLE
do not look PASSED; two open findings are both named; an ended run without a final report
says "The simulation ended. No final report was received." Rows run in four levels: what
was observed, the finding, what is not known, what to check next. Recording format is
`ota-recording/2` with assessment, checks, check reasons and suspended ids; the page
refuses every other format. The recording, both screenshots and the engine-case fixtures
are regenerated from exported data.
