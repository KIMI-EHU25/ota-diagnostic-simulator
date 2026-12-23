# Toolchain record

Recorded on 2026-12-23 from the version commands below on the authoring host (macOS,
arm64). The system Node remains installed next to the pinned Node 22 runtime.

| Component | Required | Observed on this host |
|---|---|---|
| Python | 3.12.x | 3.12.13 (`uv run --frozen python --version`) |
| uv | pinned dependency manager | 0.12.3 |
| Node.js | 22.x | 22.24.0 |
| npm | 10.9.9 | 10.9.9 |
| PostgreSQL | 16.x | 16.14 (local Homebrew server, port 5432) |
| Docker client | — | 29.10.2 |
| Docker server | — | 29.5.2 (Colima aarch64 VM) |
| Docker Compose | v2 | v2.40.3 |
| Colima | — | 0.10.3 |
| Git | available | 2.54.0 |

The repository deliberately pins:

- Python 3.12.13 in `.python-version`.
- Node.js 22.24.0 in `.node-version` and `frontend/.nvmrc`, with the `node >=22 <23`
  engine range in `frontend/package.json`.
- npm 10.9.9 in `frontend/package.json` (`engines` and `packageManager`), enforced by
  `frontend/.npmrc` (`engine-strict=true`).
- Exact Python dependency and dev-tool versions in `pyproject.toml`; `uv.lock` pins the
  resolved graph. The M2 runtime pins are FastAPI 0.168.4, Uvicorn 0.58.0,
  SQLAlchemy[asyncio] 2.1.10, asyncpg 0.32.0 and Alembic 1.20.1; HTTPX 0.29.0 is the test
  client. There is one database driver (asyncpg).
- TypeScript 5.9.2 and `@playwright/test` 1.66.1 in `frontend/package.json` and
  `frontend/package-lock.json`.

Version commands used for this record:

```bash
uv run --frozen python --version   # Python 3.12.13
uv --version                       # uv 0.12.3
psql --version                     # psql (PostgreSQL) 16.14 (Homebrew)
colima version                     # colima version 0.10.3
docker version                     # client 29.10.2, server 29.5.2
docker compose version             # Docker Compose version v2.40.3
git --version                      # git version 2.54.0 (Apple Git-157)
```

## Selecting Node 22

Node 22.24.0 with npm 10.9.9 is installed under `$HOME/.local/opt/node-v22.24.0/bin`.
The default system Node is 24.13.0 with npm 11.6.2 (`/usr/local/bin`) and is not used
for this project. Prepend the Node 22 directory to `PATH` for every frontend command:

```bash
export PATH="$HOME/.local/opt/node-v22.24.0/bin:$PATH"
node --version   # v22.24.0
npm --version    # 10.9.9
```

`frontend/.npmrc` sets `engine-strict=true`, so npm enforces the `engines` range.
Running `npm ci` with the system Node 24.13.0/npm 11.6.2 fails with `EBADENGINE`
(required `node >=22 <23` and `npm 10.9.9`) before installing; select Node 22 first.

## Docker and Docker Compose

Docker Engine runs in a Colima virtual machine (runtime `docker`, architecture
`aarch64`, macOS Virtualization.Framework) in the `colima` context. Start it before
Docker commands and stop it afterwards:

```bash
colima start
docker version
docker compose version
colima stop
```

Observed: Colima 0.10.3, Docker client 29.10.2, Docker server 29.5.2, Docker Compose
v2.40.3. `docker version` reports the client negotiating Docker API 1.54 with the
server. Compose is the `docker compose` plugin.

## Reproduction checks

Run on 2026-12-23 with the Node 22 directory first on `PATH`:

| Command | Observed result |
|---|---|
| `uv sync --frozen` | exit 0; `uv lock --check` exit 0; lock files unchanged |
| `cd frontend && npm ci` | exit 0; added 4 packages, audited 5 packages, 0 vulnerabilities; `package-lock.json` unchanged |
| `cd frontend && npm run typecheck` | exit 0; `tsc --noEmit` reported no errors |
| `cd frontend && npx playwright install chromium` | exit 0; Playwright 1.66.1, Chromium 161.0.8219.4 and its headless shell installed |

`npx playwright install chromium` is the documented browser installation command. The
browser is installed for the later UI milestone: a headless Chromium launch reports
version 161.0.8219.4 (Playwright build 1260). No browser tests or running UI exist yet.

## Database and API checks

The local PostgreSQL 16.14 installation is used only through disposable clusters; nothing
in this repository uses the owner's server on port 5432.

```bash
./scripts/check-m1.sh                 # 352 engine tests, no database service
./scripts/test-db.sh uv run --frozen pytest backend/tests/integration
./scripts/check.sh                    # all static checks and all tests with a temporary PostgreSQL
```

`scripts/test-db.sh <command...>` runs `initdb` in a fresh temporary directory, starts
PostgreSQL on a free loopback port with trust authentication, exports the four `OTA_*`
URLs for a database ending in `_test`, runs the command, and always stops and removes the
cluster. Tests fail rather than skip if their database is unreachable and refuse a
database name that does not end in `_test`.

```bash
export OTA_BOOTSTRAP_DATABASE_URL=postgresql+asyncpg://postgres:pw_postgres@127.0.0.1:PORT/postgres
export OTA_MIGRATION_DATABASE_URL=postgresql+asyncpg://ota_owner:pw_ota_owner@127.0.0.1:PORT/ota_dev_test
export OTA_DATABASE_URL=postgresql+asyncpg://ota_app:pw_ota_app@127.0.0.1:PORT/ota_dev_test
export OTA_TECHNICIAN_DATABASE_URL=postgresql+asyncpg://ota_technician:pw_ota_technician@127.0.0.1:PORT/ota_dev_test
uv run --frozen python -m ota_sim.manage bootstrap
uv run --frozen python -m ota_sim.manage migrate
uv run --frozen python -m ota_sim.manage seed
uv run --frozen uvicorn ota_sim.api.app:app
```

`ota_app` owns writes and Lab reads; `ota_technician` can read only the six technician
views. The application never uses `ota_owner`, and every URL password is supplied by the
environment. The API is documented at `/docs` and served under `/api/v1`. See
[docs/database.md](database.md) for the schema, rights and migration/seed behaviour.
