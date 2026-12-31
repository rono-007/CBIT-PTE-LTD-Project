#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

export HOTEL_MODE="${HOTEL_MODE:-simulator}"
export RUN_ID="${RUN_ID:-${HOTEL_MODE}-run-1}"
export HOTEL_DB_PATH="${HOTEL_DB_PATH:-./data/hotel_ops.db}"
export API_HOST="${API_HOST:-127.0.0.1}"
export API_PORT="${API_PORT:-8000}"
export WEB_HOST="${WEB_HOST:-127.0.0.1}"
export WEB_PORT="${WEB_PORT:-3000}"
export SIMULATOR_HOST="${SIMULATOR_HOST:-127.0.0.1}"
export SIMULATOR_PORT="${SIMULATOR_PORT:-8010}"
export PYTHONPATH="${ROOT_DIR}/packages/hotel_core/src:${ROOT_DIR}/apps/api/src:${ROOT_DIR}/apps/worker/src:${ROOT_DIR}/apps/simulator/src:${PYTHONPATH:-}"

if [[ "$HOTEL_MODE" == "practice" || "$HOTEL_MODE" == "final" ]]; then
  if [[ -z "${HOTEL_API_KEY:-}" ]]; then
    echo "ERROR: HOTEL_API_KEY must be set when HOTEL_MODE=${HOTEL_MODE}." >&2
    exit 1
  fi
fi

PIDS=()
cleanup() {
  echo "Stopping hotel operations services gracefully..."
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done
  wait || true
}
trap cleanup INT TERM EXIT

if [[ "$HOTEL_MODE" == "simulator" ]]; then
  echo "Starting local simulator on http://${SIMULATOR_HOST}:${SIMULATOR_PORT}..."
  python3 -m hotel_simulator &
  PIDS+=($!)
  sleep 1
fi

echo "Starting FastAPI backend on http://${API_HOST}:${API_PORT} (mode=${HOTEL_MODE}, run_id=${RUN_ID})..."
python3 -m hotel_api &
PIDS+=($!)
sleep 1

echo "Starting autonomous worker (armed) for run_id=${RUN_ID}..."
python3 -m hotel_worker &
PIDS+=($!)

if [[ -d "apps/web/node_modules" ]]; then
  echo "Starting Next.js dashboard on http://${WEB_HOST}:${WEB_PORT}..."
  (cd apps/web && npm run dev) &
  PIDS+=($!)
else
  echo "NOTE: apps/web/node_modules not found. Run 'cd apps/web && npm install' before starting the web UI."
fi

wait
