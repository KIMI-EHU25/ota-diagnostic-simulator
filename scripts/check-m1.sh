#!/usr/bin/env bash
# Run the complete M1 static-analysis and test suite after `uv sync --frozen`.
set -euo pipefail

cd "$(dirname "$0")/.."
uv lock --check
uv run --frozen ruff check backend scripts
uv run --frozen ruff format --check backend scripts
uv run --frozen pytest
