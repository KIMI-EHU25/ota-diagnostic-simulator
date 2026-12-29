#!/usr/bin/env bash
# Run the live source against a real API and a disposable PostgreSQL 16 on a free port.
# This is not part of `npm test`; the runner uses frontend/vitest.real.config.ts.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
export PATH="$HOME/.local/opt/node-v22.24.0/bin:$PATH"
exec ./scripts/test-db.sh bash -c '
    set -euo pipefail
    cd "'"$REPO"'"
    uv sync --frozen >/dev/null
    .venv/bin/python -m ota_sim.manage bootstrap
    .venv/bin/python -m ota_sim.manage migrate
    .venv/bin/python -m ota_sim.manage seed
    PORT="$(python3 - <<PY
import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])
PY
)"
    BASE="http://127.0.0.1:${PORT}/api/v1"
    LOG="$(mktemp)"
    .venv/bin/python -m uvicorn ota_sim.api.app:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
    PID=$!
    trap "kill $PID 2>/dev/null || true; rm -f $LOG" EXIT
    for _ in $(seq 1 150); do
        if curl -sf "$BASE/health/ready" >/dev/null; then break; fi
        sleep 0.1
    done
    cd frontend
    BASE="$BASE" BACKEND_PID="$PID" ./node_modules/.bin/vitest run --config vitest.real.config.ts
'
