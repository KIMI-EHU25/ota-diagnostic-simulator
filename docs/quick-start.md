# Quick start

Two different things: the **public demo** (A, B) replays a recording. The **simulation backend** (C to G) runs new simulations on your computer, and the live page (I) shows them. Section J starts all of it in containers. The demo never talks to a backend.

B to G need the source code of the release:
```bash
git clone --branch v0.2.0-beta.2 https://github.com/KIMI-EHU25/ota-diagnostic-simulator.git
cd ota-diagnostic-simulator
```
Or download the source archive from the [release page](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/releases/tag/v0.2.0-beta.2) and unpack it. An earlier version is already installed? Go to [H](#h-update-from-v020-beta1).

## A. The recorded demo
Open <https://kimi-ehu25.github.io/ota-diagnostic-simulator/>. It replays recorded engine output. No simulation runs.

## B. The demo page on your computer
Needs Node 22.24.0.
```bash
./scripts/demo.sh
```
Open the address that the script prints.

## C. The simulation backend
Needs CPython 3.12.13, uv 0.12.3 and a PostgreSQL 16 server for which you know an administrator password. Use a server or container that holds nothing important. The commands create the roles `ota_owner`, `ota_app` and `ota_technician` and one database.

Choose three passwords for the new roles. A password is part of an address, so special characters must be URL-encoded: `@` is `%40`, `:` is `%3A`, `/` is `%2F`, `#` is `%23`, `%` is `%25`. Every address must contain a password. Do not write real passwords into files of this repository.

```bash
uv sync --frozen
export OTA_BOOTSTRAP_DATABASE_URL=postgresql+asyncpg://postgres:ADMIN_PW@127.0.0.1:5432/postgres
export OTA_MIGRATION_DATABASE_URL=postgresql+asyncpg://ota_owner:OWNER_PW@127.0.0.1:5432/ota_dev_test
export OTA_DATABASE_URL=postgresql+asyncpg://ota_app:APP_PW@127.0.0.1:5432/ota_dev_test
export OTA_TECHNICIAN_DATABASE_URL=postgresql+asyncpg://ota_technician:TECH_PW@127.0.0.1:5432/ota_dev_test
uv run --frozen python -m ota_sim.manage bootstrap
uv run --frozen python -m ota_sim.manage migrate
uv run --frozen python -m ota_sim.manage seed
```
All three commands can be repeated. `seed` adds the default policy, five scenarios and the vehicle `SYN-VEH-001`; it never replaces sessions that you made.

```bash
uv run --frozen uvicorn ota_sim.api.app:app
```
Start **one** server process. A second one on the same database waits for 20 seconds and then ends. `http://localhost:8000/api/v1/health/ready` answers 200 when everything is in place. With `OTA_LOG_FILE=/path/to/server.log` the server keeps its log in a file as well, at most five files of 10 MiB (source on `main`, not in v0.2.0-beta.2).

**Backup and restore.** Stop the backend first.
```bash
pg_dump --format=custom --file=ota-backup.dump --host=127.0.0.1 --port=5432 --username=postgres ota_dev_test
```
To restore into a new, empty server: run `bootstrap` there, then
```bash
pg_restore --clean --if-exists --exit-on-error --host=127.0.0.1 --port=5432 --username=postgres --dbname=ota_dev_test ota-backup.dump
```
and use the program version that made the backup.

## D. The tests
```bash
./scripts/check-m1.sh
./scripts/check.sh
```
The first command needs no database. The second runs the complete backend suite with its own temporary PostgreSQL; it needs the programs of PostgreSQL 16 on the `PATH` and takes several minutes. Some tests make their old database with the code of `v0.2.0-beta.1` and `v0.2.0-beta.2`, so they need both tags; in a shallow clone run `git fetch --depth 1 origin tag v0.2.0-beta.1` and the same for `v0.2.0-beta.2` first.
```bash
cd frontend
npm ci
npm test
npm run build
npx playwright install chromium
npm run playwright
```

## E. The API in the browser
With the backend running: <http://localhost:8000/docs>. The machine-readable form is `/openapi.json`.

## F. One simulation from start to end
The scenario is a transfer stall. **The simulated update is meant to fail:** no byte arrives after 400 s, and after 300 s without progress the vehicle gives up. The expected end is `observed_outcome: FAILED`. That is a correct run of the simulator, not a problem of your installation.

The session starts at 5x. It would need about two and a half minutes, so there is time to look around.
```bash
API=http://localhost:8000/api/v1
VEHICLE=$(curl -s "$API/vehicles" | python3 -c 'import json,sys; print(next(v["id"] for v in json.load(sys.stdin)["items"] if v["synthetic_code"]=="SYN-VEH-001"))')
SCENARIO=$(curl -s "$API/scenarios" | python3 -c 'import json,sys; print(next(s["id"] for s in json.load(sys.stdin)["items"] if s["slug"]=="actual_stall"))')
SESSION=$(curl -s -X POST "$API/sessions" -H 'content-type: application/json' \
  -d "{\"vehicle_id\":\"$VEHICLE\",\"scenario_id\":\"$SCENARIO\",\"target_version\":\"SYN-1.5.0\",\"speed\":5}" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -s -X POST "$API/sessions/$SESSION/start"
```
Look at it as often as you like; `sim_ms` grows.
```bash
curl -s "$API/sessions/$SESSION"
```
Pause it. The simulated time stands still.
```bash
curl -s -X POST "$API/sessions/$SESSION/pause"
```
Change the speed and go on.
```bash
curl -s -X PATCH "$API/sessions/$SESSION/speed" -H 'content-type: application/json' -d '{"speed":"instant"}'
curl -s -X POST "$API/sessions/$SESSION/resume"
```
Wait for the end, at most two minutes.
```bash
for i in $(seq 1 120); do
  STATE=$(curl -s "$API/sessions/$SESSION" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["runner_state"], d["observed_outcome"])')
  echo "$STATE"
  case "$STATE" in FINISHED*|CANCELLED*|RESTART_PAUSED*) break;; esac
  sleep 1
done
```
The last line is `FINISHED FAILED`.
What a technician can know about this session:
```bash
curl -s "$API/sessions/$SESSION/diagnostics"
```
All visible events, the last state, then the end of the stream:
```bash
curl -sN "$API/sessions/$SESSION/stream"
```

**Reading the answers**
- `runner_state` says what the simulation does. `observed_outcome` says what the vehicle reported. FINISHED does not mean that the update succeeded.
- `requested_speed` is what you asked for. `achieved_speed` is measured on this computer over the last ten seconds. It is null in the first ten seconds and whenever the session does not run. `instant` means no intentional delay, not unlimited speed.
- **409** means that the present state does not allow the command. Nothing was changed; the answer names the allowed commands. `start` after the end is an example.
- **429** means that a limit was reached and nothing was stored; `details` names it.
- **503 after a command** means that the result could not be confirmed. The change may have been stored. **Look at the session first, then decide.** Sending the same command again does no harm, but if something else changed the session in between, it may no longer be what you want.
- `RESTART_PAUSED` means that the backend or the database was interrupted. Send `resume` when you want the session to go on.

## G. The three 50% cases, live
The same comparison as in the demo, but simulated now on your computer. One request creates three sessions. Repeating it with the same key returns the same three. The commands write a few small files into the present folder, so use an empty one.
```bash
API=http://localhost:8000/api/v1
KEY=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -s -X POST "$API/comparisons/50" -H 'content-type: application/json' -H "Idempotency-Key: $KEY" -d '{"speed":60}' > bundle.json
python3 -c 'import json; print("\n".join(json.load(open("bundle.json"))["session_ids"]))' > ids.txt
while read -r ID; do curl -s -o /dev/null -X POST "$API/sessions/$ID/start"; done < ids.txt
```
All three stop by themselves at the same simulated second, 640 s, 600 s after the start of the download. At 60x that takes about 11 seconds, longer on a busy computer. Wait until all three have arrived:
```bash
for i in $(seq 1 120); do
  N=$(curl -s "$API/sessions/compare?ids=$(paste -sd, ids.txt)" | python3 -c 'import json,sys; print(sum(x["session"]["pause_reason"]=="BARRIER" for x in json.load(sys.stdin)["items"]))')
  echo "$N of 3 have arrived"
  if [ "$N" = 3 ]; then break; fi
  sleep 1
done
```
Then compare:
```bash
curl -s "$API/sessions/compare?ids=$(paste -sd, ids.txt)" > compare.json
python3 - <<'PY'
import json
for item in json.load(open("compare.json"))["items"]:
    value = lambda name: (lambda r: r["value"] if r["state"] == "CURRENT" else f"unknown, last {(r['last'] or {}).get('value')}")(item["readings"][name])
    failed = [c["code"] for c in item["diagnosis"]["checks"] if c["result"] == "FAILED"]
    print(item["session"]["synthetic_code"], "| display:", value("owner_display_pct"), "| received:", value("received_progress_pct"), "|", item["diagnosis"]["assessment"], failed)
PY
```
The order of the three is mixed on purpose and no answer names a case. Let them run to the end and save a report of each:
```bash
while read -r ID; do curl -s -o /dev/null -X POST "$API/sessions/$ID/resume"; done < ids.txt
for i in $(seq 1 120); do
  N=$(curl -s "$API/sessions/compare?ids=$(paste -sd, ids.txt)" | python3 -c 'import json,sys; print(sum(x["session"]["runner_state"]=="FINISHED" for x in json.load(sys.stdin)["items"]))')
  echo "$N of 3 have ended"
  if [ "$N" = 3 ]; then break; fi
  sleep 1
done
while read -r ID; do curl -s "$API/sessions/$ID/report?format=html" -o "report-$ID.html"; done < ids.txt
```
Open the three files in a browser. One update failed, one completed, and one stays `UNCONFIRMED`, because its vehicle never reported a result.

## H. Update from v0.2.0-beta.1
1. Stop the backend.
2. Make a backup and try to restore it, see C. After the migration the old version cannot use this database any more; the backup is the only way back.
3. Get the source of the new release: in a git clone `git fetch --tags origin`, then `git checkout v0.2.0-beta.2`; or download the source archive of the release into a new folder. `uv sync --frozen` alone does not fetch it.
4. In that folder install the packages: `uv sync --frozen`. Use the same database addresses as before, the four `export` lines of C.
5. `uv run --frozen python -m ota_sim.manage migrate`. Without this step `/api/v1/health/ready` answers 503 `SCHEMA_MISMATCH`. If it fails, it changes nothing; correct the cause and run it again.
6. `uv run --frozen python -m ota_sim.manage seed`. It adds policy 1.1.0 and can be repeated. **Do not leave it out:** v0.2.0-beta.2 does not notice when it is missing, and creating a session then answers 500. The source on `main` answers 503 `DEFAULT_POLICY_MISSING` until the step is done; sessions that you made stay readable.
7. Start one backend process.

`last_event_id` now counts only events that a technician may see. Discard event cursors from earlier versions: load a new snapshot, then follow the stream from there.

## I. The live pages
Not in v0.2.0-beta.2: it needs the source on `main` (`git checkout main` in the clone) for the backend and the page. If the database was made with v0.2.0-beta.2, nothing has to be migrated.

Needs Node 22.24.0 and the backend from C on port 8000. In a second terminal, in the folder of the clone:
```bash
cd frontend
npm ci
npm run build:live
npm run preview:live
```
Open <http://127.0.0.1:4174/live.html>. The overview counts all stored sessions and has two ways to begin:

- **Launch Demo Scenario** makes one vehicle, starts its update at 60x and opens its page. After about 7 seconds on the clock the download stops, and about 2 seconds later the finding opens, with the reports it stands on. The simulated update is meant to fail.
- **Compare 50% Conditions** starts three vehicles. All three stop 600 s after the start of the download. Look at them, save the reports, then press **Play**. **In detail** in the head of a column opens one vehicle with its values, charts, findings and log; **Back to the comparison** leads to the same run.

**History** lists every stored session with its report. **Lab** chooses what is simulated: one of four presets, the vehicle, the version, the seed and the speed. It shows before the start what will happen, controls one session, and lists the stored ones.

When a session has ended, the lab also leads to its evaluation: what really happened, beside what the engine said. That needs a token of your choice. Start the backend with it, and type it on that page:
```bash
OTA_EVALUATOR_TOKEN=choose-your-own uv run --frozen uvicorn ota_sim.api.app:app
```
One window of a browser has the live connection. The pages run only on your own computer and are tested in Chromium only.

## J. Everything in containers
Needs only Docker with Compose, no Python, Node or PostgreSQL. Not in v0.2.0-beta.2: it needs the source on `main`. On macOS start Docker Desktop or Colima first; on Linux use Docker Engine 28 or newer.
```bash
docker compose up --build
```
The first start takes a few minutes. Then open <http://localhost:5173> and press **Launch Demo Scenario** or **Compare 50% Conditions**; [I](#i-the-live-pages) says what the pages show. The API documents are at <http://localhost:8000/docs>. Ctrl-C ends everything; your sessions are kept.

If the ports 5173 and 8000 are in use:
```bash
OTA_PAGE_PORT=5180 OTA_API_PORT=8010 docker compose up --build
```
Everything is open only on your own computer. [containers.md](containers.md) has stopping, recovery, backup and reset.
