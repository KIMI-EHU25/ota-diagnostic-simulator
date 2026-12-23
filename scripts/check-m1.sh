#!/usr/bin/env bash
# Run the M1 static-analysis and engine test suite after `uv sync --frozen`.
# PostgreSQL integration tests live under backend/tests/integration and are excluded:
# this suite runs without a database.
set -euo pipefail

cd "$(dirname "$0")/.."
uv lock --check
uv run --frozen ruff check backend scripts
uv run --frozen ruff format --check backend scripts
uv run --frozen pytest --ignore=backend/tests/integration
