#!/usr/bin/env bash
# Compare the installed programs with the versions this repository is pinned to.
#
#   scripts/check-versions.sh                  all five programs on this computer
#   scripts/check-versions.sh node npm         only these (python uv node npm postgres)
#   scripts/check-versions.sh --containers     all five inside the running containers
#
# Every line names the expected and the found version.  One wrong or missing program makes
# the exit status 1.  PYTHON=/path/to/python checks that interpreter instead of the one uv
# selects for this project.  The image builds run this script too.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2

EXPECTED_PYTHON="$(tr -d '[:space:]' < .python-version)"
EXPECTED_UV="0.12.3"
EXPECTED_NODE="$(tr -d '[:space:]' < .node-version)"
EXPECTED_NPM="$(sed -n 's/.*"packageManager": *"npm@\([0-9.]*\)".*/\1/p' frontend/package.json)"
EXPECTED_POSTGRES="16"

IN_CONTAINERS=0
if [ "${1:-}" = "--containers" ]; then
    IN_CONTAINERS=1
    shift
fi

local_python() {
    local python="${PYTHON:-}"
    if [ -z "$python" ] && [ -x .venv/bin/python ]; then python=.venv/bin/python; fi
    if [ -z "$python" ]; then python="$(uv python find 2>/dev/null)" || python=""; fi
    "${python:-python3}" --version
}

inside() { docker compose exec -T "$@"; }

# Print what the program says about itself.
ask() {
    if [ "$IN_CONTAINERS" = 1 ]; then
        case "$1" in
            python) inside backend python --version ;;
            uv) inside backend sed -n 's/^uv .*found \([0-9.]*\).*/\1/p' build-versions.txt ;;
            node) inside page node --version ;;
            npm) inside page npm --version ;;
            postgres) inside postgres postgres --version ;;
        esac
    else
        case "$1" in
            python) local_python ;;
            uv) uv --version ;;
            node) node --version ;;
            npm) npm --version ;;
            postgres) initdb --version ;;
        esac
    fi
}

check() {
    local name="$1" expected="$2" found
    found="$(ask "$name" 2>/dev/null | grep -Eo '[0-9]+(\.[0-9]+)+' | head -n 1)"
    if [ "$found" = "$expected" ] || { [ "$name" = postgres ] && [[ "$found" == "$expected".* ]]; }; then
        printf '%-9s expected %-8s found %-8s ok\n' "$name" "$expected" "$found"
    else
        printf '%-9s expected %-8s found %-8s WRONG VERSION\n' \
            "$name" "$expected" "${found:-nothing}" >&2
        FAILED=1
    fi
}

if [ "$#" -eq 0 ]; then set -- python uv node npm postgres; fi
FAILED=0
for name in "$@"; do
    case "$name" in
        python) check python "$EXPECTED_PYTHON" ;;
        uv) check uv "$EXPECTED_UV" ;;
        node) check node "$EXPECTED_NODE" ;;
        npm) check npm "$EXPECTED_NPM" ;;
        postgres) check postgres "$EXPECTED_POSTGRES" ;;
        *)
            echo "check-versions: unknown program: $name" >&2
            exit 2
            ;;
    esac
done
if [ "$FAILED" -ne 0 ]; then
    echo "check-versions: install the expected versions first, see docs/toolchain.md" >&2
fi
exit "$FAILED"
