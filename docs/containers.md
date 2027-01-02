# The simulator in containers

One command builds and starts everything on your own computer: the database, the backend and
the live page. You need Docker with Compose and the source code, no Python, no Node and no
PostgreSQL. All data are synthetic.

Commands marked **DELETES DATA** stand only in [Restore](#restore) and [Reset](#reset). No
other command on this page removes a session.

Run every command in the folder of the clone. They are the same on macOS and on Linux.
[What was tried](#what-was-tried) says on which systems they were run.

## Before the first start

**macOS.** Start Docker Desktop, or Colima with `colima start`.

**Linux.** Use Docker Engine 28 or newer. Before version 28 a computer in the same local
network could reach a port that is published on `127.0.0.1`. Your user must be allowed to use
Docker (`docker ps` answers without an error).

Two ports must be free, 5173 for the page and 8000 for the API. This command prints nothing
when they are:
```bash
lsof -nP -iTCP:5173 -iTCP:8000 -sTCP:LISTEN
```
**With Colima do not leave this out.** If another program on the Mac holds a port, Colima
reports no error: the start looks good, and the other program answers at the address.

## Start
```bash
docker compose up --build
```
The first start downloads the base images and builds two images, which takes a few minutes.
Nothing has to be typed or edited. When the log says `Uvicorn running`, and the lines of `page`
appear, open:

| Address | What it is |
|---|---|
| <http://localhost:5173> | the technician's page with the live comparison; its head links to the other pages |
| <http://localhost:8000/docs> | the API documents |
| <http://localhost:8000/api/v1/health/ready> | 200 when backend and database are ready |

The log also names `0.0.0.0` and an address that begins with `172.`. Those are the insides of
the containers. On your computer only `127.0.0.1` is open, and the database is not published
at all.

The same start in the background; it comes back when everything is ready:
```bash
docker compose up --build --detach --wait
```
See what runs, and read the log:
```bash
docker compose ps --all
docker compose logs --tail 50
```
`prepare-database` stands at `Exited (0)`. That is right: it does its work once and ends. Each
container keeps at most five log files of 10 MiB; older lines are dropped.

**After an update of the source**, make a [backup](#backup) and use the same command. The new
backend starts after the database has been migrated.

**Without a network** the start works when the images have been built once. Leave `--build` out:
```bash
docker compose up --detach --wait
```

### Other ports
```bash
OTA_PAGE_PORT=5180 OTA_API_PORT=8010 docker compose up --detach --wait
```
Then the addresses are `localhost:5180` and `localhost:8010`. Give the variables at every
`up`, or write them into a file named `.env` beside `compose.yaml`. Git ignores that file.

### Passwords
The four database passwords have synthetic defaults, which stand in `compose.yaml`. They are
valid only between the containers. To use your own, set them in the shell or in `.env`
**before the first start**:

| Variable | Whose password |
|---|---|
| `OTA_DB_ADMIN_PASSWORD` | administrator of the database server |
| `OTA_DB_OWNER_PASSWORD` | `ota_owner`, for bootstrap, migrate and seed |
| `OTA_DB_APP_PASSWORD` | `ota_app`, for the backend |
| `OTA_DB_TECHNICIAN_PASSWORD` | `ota_technician`, for what the technician sees |

Letters, digits and `. _ ~ -` are allowed. The last three can be changed later: set the new
value and run `docker compose up --detach --wait`. The administrator password belongs to the
data volume and stays the one of its first start.

### The evaluation
The page `evaluation.html` shows what really happened in an ended simulation. It asks for a token
that you choose yourself. Without one it stays closed, which is the default. Set it in the shell or
in `.env`; it needs visible ASCII characters without spaces:
```bash
OTA_EVALUATOR_TOKEN=choose-your-own docker compose up --detach --wait
```
Everybody who knows the token and uses this computer can then read the truth. Whoever wants to
diagnose a vehicle without knowing it should not have it. Start again without the variable to close
it.

## Seed
Every start runs `bootstrap`, `migrate` and `seed`. They add what is missing and change no
session. To run them again by hand, also while the backend runs:
```bash
docker compose run --rm prepare-database
```

## Stop
In the terminal of `docker compose up` press Ctrl-C once. For a start in the background:
```bash
docker compose stop
```
The page ends first, then the backend, then the database. The backend closes open streams,
ends within 15 s and writes `Application shutdown complete.` The terminal of `up` may no longer
show that line, but the log has it:
```bash
docker compose logs --tail 3 backend
```
Go on later with `docker compose up --detach --wait`. To remove the containers as well and
**keep the data**:
```bash
docker compose down
```
The sessions are in the volume `ota-diagnostic-simulator_database`.

## Recovery
Nothing starts again by itself, so a failure stays visible. After any interruption, whether
the backend, the database or the whole computer stopped, the way back is one command:
```bash
docker compose up --detach --wait
```
Stored sessions are still there. A session that was running stands at `RESTART_PAUSED` and
stays there until a person resumes it, on the page or with the API. This lists the sessions
that wait:
```bash
curl -s "http://localhost:8000/api/v1/sessions?limit=200" | python3 -c 'import json,sys; [print(s["id"], s["runner_state"]) for s in json.load(sys.stdin)["items"] if s["runner_state"]=="RESTART_PAUSED"]'
```
Resume one with its `id`:
```bash
curl -s -X POST "http://localhost:8000/api/v1/sessions/ID/resume"
```
Use `up` and not `docker compose restart`: `restart` does not wait for the database.
[runner-recovery.md](runner-recovery.md) explains what the program does in each case.

### When something does not start
`docker compose ps --all` shows which part stopped, `docker compose logs NAME` says why.

| Message | Cause and way out |
|---|---|
| `port is already allocated` or `address already in use` | Another program holds the port. End it, or use [other ports](#other-ports). |
| The page or the API shows something else, with Colima | The same cause, without a message. See [Before the first start](#before-the-first-start). |
| `the database refuses OTA_DB_ADMIN_PASSWORD` | See [A password does not fit](#a-password-does-not-fit). |
| `may contain only letters, digits` | A password has a character that cannot stand in an address. |
| `the database does not answer` | `docker compose logs postgres` has the reason. |
| `No space left on device`, in the log of `postgres` | The disk of Docker is full. The page and the API then answer with errors that do not name the disk. Look with `docker system df`, make room, then `up` again. |
| `WRONG VERSION` | An image does not have the pinned program. The line names expected and found. |
| `0 stored sessions in this volume` after you had some | The volume is a new one. It was removed, or the project has another name (`COMPOSE_PROJECT_NAME`). |

### A password does not fit
The data volume keeps the administrator password of its first start. Set
`OTA_DB_ADMIN_PASSWORD` to that one, or remove the variable if the first start had none. If
nobody knows it, set a new one from inside the database container, which needs no password.
`synthetic-admin` is the default of `compose.yaml`:
```bash
docker compose up --detach --wait postgres
docker compose exec postgres psql --username=postgres --command="ALTER ROLE postgres PASSWORD 'synthetic-admin'"
docker compose up --detach --wait
```

## Versions
With the containers running:
```bash
scripts/check-versions.sh --containers
```
It compares Python, uv, Node, npm and PostgreSQL with the pinned versions and ends with an error
when one differs. uv is used only to build the image, so its version is the one written down
during that build. Without `--containers` the script checks the programs on your computer, which
you need only for the way without containers. The build runs it too, so a wrong base image
does not become an image.

## Tests
This starts the containers from a clean copy of your last commit and checks what this page
promises about them. It runs a comparison, starts a second backend that has to give up,
interrupts the run in four ways, and removes everything it made. It has its own project and its
own volume, so your sessions stay as they are. It needs Git and Python 3.12 or newer, and takes
about two minutes when the images have been built before:
```bash
OTA_PAGE_PORT=5180 OTA_API_PORT=8010 python3 scripts/smoke_containers.py
```
The tests of the program itself do not run in these containers; see
[quick-start.md](quick-start.md#d-the-tests).

## Backup
Stop the backend, so that nothing is written, and save the database beside the clone:
```bash
docker compose stop backend
docker compose exec -T postgres pg_dump --username=postgres --format=custom ota_local > ../ota-backup.dump
docker compose up --detach --wait
```

### Restore
**DELETES DATA.** The backup takes the place of everything that is in the database now. If the
command fails, it changes nothing.
```bash
docker compose stop backend
docker compose exec -T postgres pg_restore --username=postgres --dbname=ota_local --clean --if-exists --single-transaction < ../ota-backup.dump
docker compose up --detach --wait
```
Use the version of the program that made the backup, or a newer one.

## Reset
**DELETES DATA. This removes every stored session of this project and cannot be undone.** It
touches no other project. Normal use never needs it.
```bash
docker compose down --volumes
```
The next start makes a new, empty database.

To remove the two built images too, without touching the data:
```bash
docker compose down --rmi local
```

## What this start does not give
- **No public server.** There is no login and no encryption. Both ports are open only to
  programs on your own computer. Do not publish them on another address.
- **No second backend.** One process owns the simulation. Do not scale the service: a second
  backend on the same database ends after 20 s without a change.
- **No access to the hidden truth.** No evaluator token is set, so the API answers 403 there,
  as it does without containers. [The evaluation](#the-evaluation) says how to set one.
- **No automatic restart** and no automatic resume.
- **No tests, no recorded demo.** For those see [quick-start.md](quick-start.md).

## How it is built

| Service | Runs | Knows |
|---|---|---|
| `postgres` | the whole time; not published | its administrator password |
| `prepare-database` | once at every start, then ends | the administrator and all three roles |
| `backend` | one process, as user 10001 | only `ota_app` and `ota_technician` |
| `page` | Vite's preview server, as user `node` | no password; it cannot reach the database |

- The base images are pinned by the digest of their multi-platform index, so arm64 and x86-64
  use the same lines.
- `frontend/vite.live.config.ts` accepts only an API on `127.0.0.1`, and that stays so. Inside a
  container that address is the container itself. `frontend/vite.container.config.ts` therefore
  names one other target, `http://backend:8000`, as a constant that no variable can change. The
  page and the backend do not share one network namespace, because the page would then lose its
  network whenever the backend is started again.
- The backend, the page and `prepare-database` have a read-only file system and no Linux
  capabilities. The network of the database has no way out of the computer.
- Docker shows the environment of a container to everybody who may use Docker on this computer.
  The passwords are therefore no secret from such a user.

## What was tried
On macOS with Apple silicon, Colima 0.10.3, Docker Engine 29.5.2 and Compose v2.40.3, every
command on this page was run as it stands.

**Not tried:** a Linux computer, x86-64, Docker Desktop, and Podman. The commands use nothing
that is special to macOS, and every base image exists for x86-64, but that is an expectation and
not a result. On Linux a port in use is reported by Docker itself.
