# Toolchain record

Recorded on 2026-12-22. These are local development observations, not claims about
containers that were not built on this host.

| Component | Required | Observed on this host |
|---|---|---|
| Python | 3.12.x | 3.12.13 |
| uv | pinned dependency manager | 0.12.3 |
| Node.js | 22.x | 24.13.0 (does not satisfy the required major) |
| npm | 10.9.9, shipped with Node 22.24.0 | 11.6.2 on Node 24 |
| PostgreSQL | 16.x | 16.14 (local Homebrew server) |
| Docker Compose | v2 | not installed (`docker` command absent) |
| Git | available | 2.54.0 |

The repository deliberately pins:

- Python 3.12.13 in `.python-version`.
- Node.js 22.24.0 in `.node-version`, `frontend/.nvmrc`, and `frontend/package.json`.
- npm 10.9.9 in `frontend/package.json` and `frontend/.npmrc` (`engine-strict=true`).
- Exact Python dependency and dev-tool versions in `pyproject.toml`; `uv.lock` pins the
  resolved graph.
- TypeScript 5.9.2 and `@playwright/test` 1.66.1 in `frontend/package.json` and
  `frontend/package-lock.json`. No browser tests or running UI exist yet.

## Local limitations

Node 22.24.0 and Docker Compose v2 are not installed on this host. No system software was
installed for this work and Node 24 was not substituted for Node 22. The committed
`engine-strict` setting makes `npm ci` fail visibly on the installed Node 24.13.0/npm 11.6.2;
a successful `npm ci` under the pinned Node 22 runtime has therefore not been observed.

`uv sync --frozen` succeeds. Node 22 and Docker Compose remain prerequisites for the host
setup; no container or browser evidence is claimed.

## Node setup for the browser milestone

Install Node 22.24.0 (which includes npm 10.9.9), for example with a version manager, then
verify:

```bash
node --version
npm --version
cd frontend
npm ci
npm run typecheck
npx playwright install chromium
```

The last command installs the pinned browser for the later UI milestone. It has not been
executed because Node 22 and `npm ci` are unavailable. PostgreSQL container verification
also remains for a later container setup; the current tests need no database service.
