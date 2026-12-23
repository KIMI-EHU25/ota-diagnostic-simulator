#!/usr/bin/env bash
# Run the complete static-analysis and test suite against a disposable PostgreSQL 16.
# Usage: ./scripts/check.sh   (after `uv sync --frozen`)
set -euo pipefail

cd "$(dirname "$0")/.."

exec ./scripts/test-db.sh bash -c '
    set -euo pipefail
    uv lock --check
    uv run --frozen ruff check backend scripts
    uv run --frozen ruff format --check backend scripts
    uv run --frozen pytest
'
