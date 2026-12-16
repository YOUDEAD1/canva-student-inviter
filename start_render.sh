#!/usr/bin/env sh
set -eu

(
  while true; do
    cd /app/ai_support
    ENABLE_HEALTH_SERVER=false python -m src.main || true
    echo "ai_support exited; restarting in 5s..."
    sleep 5
  done
) &

exec gunicorn server:app --bind "0.0.0.0:${PORT:-10000}" --workers 1 --threads 4 --timeout 60
