#!/usr/bin/env bash
# Браузерный smoke: поднять отдельный стенд на временной БД, засеять демо, пройти страницы Playwright.
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${BPL_SMOKE_PORT:-8090}"
BASE="http://127.0.0.1:${PORT}"
TMP="${BPL_SMOKE_DATA_DIR:-$(mktemp -d)}"
OWN_TMP=0
if [ -z "${BPL_SMOKE_DATA_DIR:-}" ]; then OWN_TMP=1; fi
LOG="${BPL_SMOKE_LOG:-var/web_smoke_server.log}"
mkdir -p var/screens var
trap 'if [ -n "${SERVER_PID:-}" ]; then kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; fi; if [ "$OWN_TMP" = 1 ]; then rm -rf "$TMP"; fi' EXIT

BPL_DATA_DIR="$TMP" BPL_SECRET_KEY="web-smoke-secret" BPL_PUBLIC_URL="$BASE" .venv/bin/python scripts/seed_demo.py >/dev/null
BPL_DATA_DIR="$TMP" BPL_SECRET_KEY="web-smoke-secret" BPL_PUBLIC_URL="$BASE" .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
SERVER_PID=$!
for i in $(seq 1 60); do
  if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
if ! curl -fsS "$BASE/healthz" >/dev/null 2>&1; then
  echo "web_smoke: сервер не поднялся (см. $LOG)" >&2
  tail -30 "$LOG" >&2 || true
  exit 1
fi
export BPL_BASE_URL="$BASE"
if [ -z "${NODE_PATH:-}" ]; then
  GLOBAL_NODE_MODULES="$(npm root -g 2>/dev/null || true)"
  export NODE_PATH="${GLOBAL_NODE_MODULES}/@playwright/mcp/node_modules"
fi
export BPL_CHROMIUM_PATH="${BPL_CHROMIUM_PATH:-$(command -v chromium 2>/dev/null || command -v chromium-browser 2>/dev/null || true)}"
node scripts/web_smoke.mjs
