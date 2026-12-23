# Open Resources

The free and open-source resources this project uses, and what was built on top of each one.
Versions are the ones pinned in [pyproject.toml](pyproject.toml), `uv.lock`,
[frontend/package.json](frontend/package.json) and [the CI workflow](.github/workflows/ci.yml).

These libraries are installed by the package managers. Their source code is not copied into this
repository; the one template-derived file is noted under Alembic. Each project keeps its own
licence.

## Runtime libraries

| Resource | Licence | What it provides | What this project adds or changes |
|---|---|---|---|
| [FastAPI](https://github.com/fastapi/fastapi) 0.168.4 | MIT | HTTP routing and OpenAPI docs | Ten read and create routes, pagination, a single error envelope that never echoes input or SQL, readiness that checks both database pools and the schema head |
| [Pydantic](https://github.com/pydantic/pydantic) 2.14.4 | MIT | Data validation | Strict observation and policy models: unknown fields rejected, numbers bounded, results read-only |
| [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy) 2.1.10 | MIT | Async database access | Two separate pool types (application and technician) and one append-only event writer |
| [Alembic](https://github.com/sqlalchemy/alembic) 1.20.1 | MIT | Schema migrations | The initial schema, roles and security-barrier views. `env.py` is customised (async engine, advisory lock so concurrent migrations queue); `script.py.mako` follows Alembic's standard template |
| [asyncpg](https://github.com/MagicStack/asyncpg) 0.32.0 | Apache-2.0 | PostgreSQL driver | Used as published |
| [Uvicorn](https://github.com/encode/uvicorn) 0.58.0 | BSD-3-Clause | ASGI server | Used as published |

## Development and test tools

| Resource | Licence | Used for | What this project adds |
|---|---|---|---|
| [pytest](https://github.com/pytest-dev/pytest) 9.2.0 | MIT | Tests | Engine, boundary, privilege, migration and API suites |
| [pytest-cov](https://github.com/pytest-dev/pytest-cov) 7.1.0 | MIT | Coverage in CI | Coverage scoped to `backend/ota_sim` |
| [Ruff](https://github.com/astral-sh/ruff) 0.17.8 | MIT | Lint and format | Rule selection in `pyproject.toml` |
| [HTTPX](https://github.com/encode/httpx) 0.29.0 | BSD-3-Clause | Calling the API in tests | Used as published |
| [uv](https://github.com/astral-sh/uv) 0.12.3 | MIT or Apache-2.0 | Locked Python environments | Frozen lockfile checked in CI |
| [Hatchling](https://github.com/pypa/hatch) 1.27.0 | MIT | Package build backend | Package path configuration |
| [TypeScript](https://github.com/microsoft/TypeScript) 5.9.2 | Apache-2.0 | Frontend type checking | Shared contract types for the future dashboard |
| [Playwright](https://github.com/microsoft/playwright) 1.66.1 | Apache-2.0 | Pinned for future browser tests | No browser tests yet |

## Platforms and services

| Resource | Licence or terms | Used for |
|---|---|---|
| [Python](https://www.python.org/) 3.12 | PSF License | Engine, API, scripts |
| [PostgreSQL](https://www.postgresql.org/) 16 | PostgreSQL License | Storage and role-based isolation |
| [Node.js](https://nodejs.org/) 22 | MIT | Frontend toolchain |
| [actions/checkout](https://github.com/actions/checkout), [actions/setup-node](https://github.com/actions/setup-node) | MIT | CI steps, pinned by commit SHA |
| [GitHub Actions](https://docs.github.com/actions) | GitHub terms, free for public repositories | Continuous integration |
| [Mermaid](https://github.com/mermaid-js/mermaid) | MIT | Diagrams in the documentation, rendered by GitHub |
| [Shields.io](https://shields.io/) | Free service | Static badges in the README |

## What is original to this project

- The OTA vehicle state machine and its exhaustive edge table.
- The virtual clock, byte-level measurement model and fault injection.
- The observation allowlist that separates simulated truth from diagnostic input.
- Diagnostic policy 1.0.0, the five rules, evidence history and finding lifecycle.
- The database schema, role matrix and technician views.
- The synthetic data, the batch regression and the tests.

## Licence of this repository

No licence has been chosen for this project yet, so default copyright applies.
