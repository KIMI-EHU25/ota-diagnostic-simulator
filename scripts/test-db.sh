#!/usr/bin/env bash
# Run one command against a disposable PostgreSQL 16 server.
#
# Usage: scripts/test-db.sh <command...>
#
# Starts PostgreSQL 16 in a fresh temporary directory on a free loopback port (port 5432
# is never used), exports a complete set of OTA_* database URLs for the fixed database
# `ota_integration_test`, runs the command from the repository root, and always stops the
# server and removes the temporary directory afterwards. The command is expected to call
# `python -m ota_sim.manage bootstrap|migrate|seed` itself; this script creates no role,
# schema, table or seed row.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_ROOT="$(pwd)"
export LC_ALL=C

if [ "$#" -eq 0 ]; then
    echo "usage: scripts/test-db.sh <command...>" >&2
    exit 2
fi

for tool in initdb pg_ctl psql python3; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "test-db: required tool not found on PATH: $tool" >&2
        exit 1
    fi
done

# The suite is certified against PostgreSQL 16; refuse to silently run on another major.
PG_VERSION="$(initdb --version 2>/dev/null || true)"
case "$PG_VERSION" in
    *" 16."*) ;;
    *)
        echo "test-db: PostgreSQL 16 is required (found: ${PG_VERSION:-unknown})" >&2
        exit 1
        ;;
esac

# A short path under /tmp keeps the Unix socket path well below the platform limit.
WORK="$(mktemp -d /tmp/ota-test-db.XXXXXX)"
PGDATA="$WORK/pg"
PGSOCK="$WORK/sock"
PGLOG="$WORK/postgres.log"
mkdir -p "$PGSOCK"

cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [ -f "$PGDATA/PG_VERSION" ]; then
        pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null 2>&1 || true
    fi
    rm -rf -- "$WORK"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Let the kernel pick a free loopback port, and never accept the owner's PostgreSQL port.
PORT="$(python3 - <<'PY'
import socket

for _ in range(100):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    if port != 5432:
        print(port)
        break
else:
    raise SystemExit("no free non-5432 loopback port")
PY
)"
if [ -z "$PORT" ] || [ "$PORT" = "5432" ]; then
    echo "test-db: could not reserve a non-5432 loopback port" >&2
    exit 1
fi

initdb -D "$PGDATA" -U postgres -A trust --no-locale --encoding=UTF8 >/dev/null
pg_ctl -D "$PGDATA" -l "$PGLOG" \
    -o "-p $PORT -k $PGSOCK -c listen_addresses=127.0.0.1" \
    -w -t 60 start >/dev/null

READY=0
for _ in $(seq 1 100); do
    if psql -h 127.0.0.1 -p "$PORT" -U postgres -d postgres -Atqc 'select 1' >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 0.1
done
if [ "$READY" -ne 1 ]; then
    echo "test-db: PostgreSQL did not become ready on port $PORT" >&2
    if [ -f "$PGLOG" ]; then
        tail -n 20 "$PGLOG" >&2 || true
    fi
    exit 1
fi

# Throwaway credentials live only in this process environment and its children.
PASSWORDS="$(python3 -c 'import secrets; print(*(secrets.token_hex(16) for _ in range(4)))')"
read -r ADMIN_PASSWORD OWNER_PASSWORD APP_PASSWORD TECHNICIAN_PASSWORD <<< "$PASSWORDS"

DB_NAME="ota_integration_test"
HOST="127.0.0.1"
export OTA_BOOTSTRAP_DATABASE_URL="postgresql+asyncpg://postgres:${ADMIN_PASSWORD}@${HOST}:${PORT}/postgres"
export OTA_MIGRATION_DATABASE_URL="postgresql+asyncpg://ota_owner:${OWNER_PASSWORD}@${HOST}:${PORT}/${DB_NAME}"
export OTA_DATABASE_URL="postgresql+asyncpg://ota_app:${APP_PASSWORD}@${HOST}:${PORT}/${DB_NAME}"
export OTA_TECHNICIAN_DATABASE_URL="postgresql+asyncpg://ota_technician:${TECHNICIAN_PASSWORD}@${HOST}:${PORT}/${DB_NAME}"
export PYTHONPATH="$REPO_ROOT/backend${PYTHONPATH:+:$PYTHONPATH}"

set +e
"$@"
STATUS=$?
set -e
exit "$STATUS"
