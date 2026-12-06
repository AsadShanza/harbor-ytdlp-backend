#!/usr/bin/env bash
set -euo pipefail

POT_PORT="${POT_PORT:-4416}"
POT_DIR="/opt/bgutil-pot/server"

if [ -f "${POT_DIR}/build/main.js" ]; then
  echo "[start] Starting bgutil PO Token HTTP server on 127.0.0.1:${POT_PORT}..."
  NODE_OPTIONS="${NODE_OPTIONS:---max-old-space-size=192}" node "${POT_DIR}/build/main.js" --port "${POT_PORT}" &
  POT_PID=$!

  POT_READY=0
  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${POT_PORT}/ping" >/dev/null 2>&1; then
      echo "[start] bgutil PO Token server is ready on 127.0.0.1:${POT_PORT}."
      POT_READY=1
      break
    fi
    if ! kill -0 "${POT_PID}" >/dev/null 2>&1; then
      echo "[start] Warning: bgutil PO Token server exited early; continuing without it."
      break
    fi
    sleep 0.5
  done
  if [ "${POT_READY}" -eq 0 ]; then
    echo "[start] Warning: bgutil PO Token server did not respond to /ping within 10s."
  fi
else
  echo "[start] Warning: bgutil server build not found at ${POT_DIR}/build/main.js"
fi

PORT="${PORT:-8080}"
echo "[start] Starting FastAPI yt-dlp service on 0.0.0.0:${PORT}..."
exec uvicorn app:app --host 0.0.0.0 --port "${PORT}" --workers 1 --limit-concurrency 4
