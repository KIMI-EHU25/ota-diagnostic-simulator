#!/usr/bin/env bash
# Build and serve the recorded comparison page on the loopback interface only.
# Usage: ./scripts/demo.sh   (optional PORT, default 4173; BASE_PATH, default /ota-demo/)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if ! command -v node >/dev/null 2>&1; then
  echo "Node 22 is required (node was not found on PATH)." >&2
  exit 1
fi
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$NODE_MAJOR" != "22" ]; then
  echo "Node 22 is required; found $(node --version). Put Node 22.24.0 first on PATH." >&2
  exit 1
fi
if ! command -v npm >/dev/null 2>&1; then
  echo "npm 10.9.9 is required (npm was not found on PATH)." >&2
  exit 1
fi

echo "Installing the pinned frontend dependencies and building the page…"
(
  cd frontend
  npm ci
  npm run build
)

PORT="${PORT:-4173}"
BASE_PATH="${BASE_PATH:-/ota-demo/}"
echo "Open http://127.0.0.1:${PORT}${BASE_PATH} (loopback only; close with Ctrl-C)."
exec env SERVE_HOST=127.0.0.1 SERVE_PORT="$PORT" SERVE_BASE_PATH="$BASE_PATH" \
  node frontend/e2e/support/serve-built.mjs
