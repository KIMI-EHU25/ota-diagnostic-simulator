# Toolchain record — M1 baseline

Recorded on 2026-12-22 before feature work. These are local development facts, not claims about containers
that could not be built on this host.

| Component | Required | Observed on this host | Status |
|---|---|---|---|
| Python | 3.12.x | 3.12.13 (`/opt/homebrew/bin/python3.12`) | available |
| uv | pinned manager | 0.12.3 | available |
| Node.js | 22.x | 24.13.0 (also `npm` 11.6.2) | **missing required major** |
| npm | 10.9.9 (Node 22.24.0 ships it) | 11.6.2 on Node 24 | **blocked by Node major** |
| PostgreSQL | 16.x | 16.14 (Homebrew, local server) | available |
| Docker Compose | v2 | command not found | **missing** |
| Git | available | 2.54.0 | available |

The repository deliberately pins:

- Python 3.12.13 in `.python-version`, with patches allowed only through a reviewed change.
- Node.js 22.24.0 in `.node-version`, `frontend/.nvmrc`, and `frontend/package.json`.
- npm 10.9.9 in `frontend/package.json` and `frontend/.npmrc` (`engine-strict=true`).
- Exact Python dependency and dev-tool versions in `pyproject.toml`; `uv.lock` pins the resolved graph.
- TypeScript 5.9.2 and `@playwright/test` 1.66.1 in `frontend/package.json` and
  `frontend/package-lock.json`. No browser tests or running UI exist in M1.

## Why two requirements are BLOCKED

- **ENV-01** requires Node 22.x and Docker Compose v2. Node 24 is installed and Docker is absent. Per the
  R01 assignment, no system software was installed and Node 24 was not used as a substitute to claim
  Node-22 evidence.
- **ENV-02** requires `npm ci` to succeed from the committed lock under the pinned runtime. `uv sync
  --frozen` was executed successfully; Node 22 was unavailable, and `.npmrc` intentionally makes the
  currently installed Node 24 fail the engine check. The lockfile can therefore be checked for consistency,
  but the required clean `npm ci` run is not claimed.

## Node setup for the next milestone

Install Node 22.24.0 (which includes npm 10.9.9), for example with a version manager, then verify:

```bash
node --version
npm --version
cd frontend
npm ci
npm run typecheck
npx playwright install chromium
```

The last command documents the pinned browser installation step for the later UI milestone. It has not
been executed because Node 22 and `npm ci` are unavailable. No Node runtime was changed by this
milestone. Docker/PostgreSQL container verification also remains for a later assigned container
milestone; no database service is needed by the M1 tests.
