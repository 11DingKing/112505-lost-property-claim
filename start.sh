#!/usr/bin/env bash
# 启动失物协同后端（默认 http://127.0.0.1:8000）。
# 加 --with-gateway 会同时在 8765 启动合作方回执桩。
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"

if [[ "${1:-}" == "--with-gateway" ]]; then
  python3 fixture_gateway.py --port "${GATEWAY_PORT:-8765}" &
  GW_PID=$!
  trap 'kill "$GW_PID" 2>/dev/null || true' EXIT
  sleep 0.6
  exec python3 app.py --port "$PORT" \
    --gateway "http://127.0.0.1:${GATEWAY_PORT:-8765}" --seed-fixtures
else
  exec python3 app.py --port "$PORT" "$@"
fi
