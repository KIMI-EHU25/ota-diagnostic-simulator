#!/usr/bin/env bash
# One command: disposable PostgreSQL 16 (free port), backend (free port), live build preview (free port).
# Everything is stopped and removed on exit, failure or Ctrl-C.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"; cd "$REPO"
export PATH="$HOME/.local/opt/node-v22.24.0/bin:$PATH"
export R15_REPO="$REPO"
exec ./scripts/test-db.sh bash -c '
  set -euo pipefail
  cd "$R15_REPO"
  .venv/bin/python -m ota_sim.manage bootstrap >/dev/null
  .venv/bin/python -m ota_sim.manage migrate >/dev/null
  .venv/bin/python -m ota_sim.manage seed >/dev/null
  free_port() { python3 -c "import socket;s=socket.socket();s.bind((\"127.0.0.1\",0));print(s.getsockname()[1]);s.close()"; }
  BPORT=$(free_port); FPORT=$(free_port); PGPORT=${PGPORT:-}
  FLAGS=$(mktemp -d); LOG=$(mktemp); PREVLOG=$(mktemp)
  BACK=""; PREV=""
  cleanup() { [ -n "$PREV" ] && kill "$PREV" 2>/dev/null || true; [ -n "$BACK" ] && kill -9 "$BACK" 2>/dev/null || true; rm -rf "$FLAGS" "$LOG" "$PREVLOG"; }
  trap cleanup EXIT INT TERM
  # A token for this run only.  A test can start the backend with other settings: the lines of "env".
  OTA_EVALUATOR_TOKEN=$(python3 -c "import secrets;print(secrets.token_urlsafe(18))"); export OTA_EVALUATOR_TOKEN
  start_backend() { (cd "$R15_REPO" && if [ -e "$FLAGS/env" ]; then set -a; . "$FLAGS/env"; set +a; fi; exec .venv/bin/python -m uvicorn ota_sim.api.app:app --host 127.0.0.1 --port "$BPORT") >>"$LOG" 2>&1 & BACK=$!; for i in $(seq 1 200); do curl -sf "http://127.0.0.1:${BPORT}/api/v1/health/ready" >/dev/null && return 0; sleep 0.05; done; return 1; }
  start_backend
  cd frontend
  npm run build:live >/dev/null
  # Not through npm: on Linux npm ends without its child, and the server would stay.
  OTA_API_TARGET="http://127.0.0.1:${BPORT}" ./node_modules/.bin/vite preview --config vite.live.config.ts --port "$FPORT" >"$PREVLOG" 2>&1 & PREV=$!
  BASE="http://127.0.0.1:${FPORT}/live.html"
  for i in $(seq 1 200); do curl -sf "$BASE" >/dev/null && break; sleep 0.05; done
  LIVE_URL="$BASE" API_URL="http://127.0.0.1:${BPORT}/api/v1" FLAGS="$FLAGS" BACKEND_LOG="$LOG" ./node_modules/.bin/playwright test --config playwright.live.config.ts ${LIVE_GREP:+--grep "$LIVE_GREP"} &
  TESTPID=$!
  while kill -0 "$TESTPID" 2>/dev/null; do
    if [ -e "$FLAGS/kill" ] && [ ! -e "$FLAGS/down" ]; then kill -9 "$BACK" 2>/dev/null || true; wait "$BACK" 2>/dev/null || true; touch "$FLAGS/down"; fi
    if [ -e "$FLAGS/up" ] && [ ! -e "$FLAGS/ready" ]; then start_backend; touch "$FLAGS/ready"; fi
    sleep 0.05
  done
  wait "$TESTPID"
'
