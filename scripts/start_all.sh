#!/usr/bin/env bash
# Starts all three Python processes in one container:
#   1) log_generator.py        — /metrics on LOG_GENERATOR_METRICS_PORT (default 8000)
#   2) dummy_metrics_service/app.py — /metrics on DUMMY_METRICS_PORT (default 8001)
#   3) cognitive_verification_detector.py — polls Prometheus (no listen port)
#
# Requires Prometheus reachable at PROMETHEUS_BASE_URL (host from inside Docker:
# often http://host.docker.internal:9090/... on Mac/Win Docker Desktop).

set -euo pipefail

pids=()

cleanup() {
  echo "[start_all] Stopping child processes..."
  for pid in "${pids[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}

trap cleanup SIGTERM SIGINT

mkdir -p "${LOG_LOG_GENERATOR_DIR:-/app/logs/log_generator}"
mkdir -p "${LOG_DUMMY_METRICS_DIR:-/app/logs/dummy_metrics}"

echo "[start_all] Starting log_generator (METRICS_PORT=${LOG_GENERATOR_METRICS_PORT:-8000})..."
METRICS_HOST="${METRICS_HOST:-0.0.0.0}" \
METRICS_PORT="${LOG_GENERATOR_METRICS_PORT:-8000}" \
LOG_DIR="${LOG_LOG_GENERATOR_DIR:-/app/logs/log_generator}" \
python /app/log_generator.py &
pids+=($!)

echo "[start_all] Starting dummy_metrics_service (METRICS_PORT=${DUMMY_METRICS_PORT:-8001})..."
METRICS_HOST="${METRICS_HOST:-0.0.0.0}" \
METRICS_PORT="${DUMMY_METRICS_PORT:-8001}" \
LOG_DIR="${LOG_DUMMY_METRICS_DIR:-/app/logs/dummy_metrics}" \
python /app/dummy_metrics_service/app.py &
pids+=($!)

echo "[start_all] Starting cognitive_verification_detector (PROMETHEUS_BASE_URL=${PROMETHEUS_BASE_URL:-})..."
PROMETHEUS_BASE_URL="${PROMETHEUS_BASE_URL:-http://host.docker.internal:9090/api/v1/query_range}" \
python /app/cognitive_verification_detector.py &
pids+=($!)

echo "[start_all] All processes started (PIDs: ${pids[*]})."
echo "[start_all]   log_generator:    http://localhost:${LOG_GENERATOR_METRICS_PORT:-8000}/metrics"
echo "[start_all]   dummy_metrics:    http://localhost:${DUMMY_METRICS_PORT:-8001}/metrics"
echo "[start_all]   detector logs:    stdout (JSON anomaly lines)"

wait
