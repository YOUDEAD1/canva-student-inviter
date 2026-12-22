#!/usr/bin/env sh
set -eu

STOP_FLAG="/tmp/ai_support.stop"
AI_PID_FILE="/tmp/ai_support.pid"
rm -f "$STOP_FLAG" "$AI_PID_FILE"

cleanup() {
  touch "$STOP_FLAG"
  if [ -f "$AI_PID_FILE" ]; then
    AI_PID="$(cat "$AI_PID_FILE" 2>/dev/null || true)"
    if [ -n "$AI_PID" ]; then
      kill -TERM "$AI_PID" 2>/dev/null || true
    fi
  fi
  if [ -n "${GUNICORN_PID:-}" ]; then
    kill -TERM "$GUNICORN_PID" 2>/dev/null || true
  fi
  if [ -n "${AI_LOOP_PID:-}" ]; then
    i=0
    while [ "$i" -lt 20 ]; do
      if [ -f "$AI_PID_FILE" ]; then
        CUR_PID="$(cat "$AI_PID_FILE" 2>/dev/null || true)"
        if [ -z "$CUR_PID" ] || ! kill -0 "$CUR_PID" 2>/dev/null; then
          break
        fi
      else
        break
      fi
      i=$((i + 1))
      sleep 0.5 2>/dev/null || sleep 1
    done
    kill -TERM "$AI_LOOP_PID" 2>/dev/null || true
  fi
  wait 2>/dev/null || true
}

trap 'cleanup; exit 0' TERM INT

(
  while [ ! -f "$STOP_FLAG" ]; do
    cd /app/ai_support
    ENABLE_HEALTH_SERVER=false python -m src.main &
    CHILD_PID=$!
    echo "$CHILD_PID" > "$AI_PID_FILE"
    wait "$CHILD_PID" || true
    rm -f "$AI_PID_FILE"
    [ -f "$STOP_FLAG" ] && break
    echo "ai_support exited; restarting in 5s..."
    sleep 5
  done
) &
AI_LOOP_PID=$!

gunicorn server:app --bind "0.0.0.0:${PORT:-10000}" --workers 1 --threads 4 --timeout 60 &
GUNICORN_PID=$!

wait "$GUNICORN_PID" || true
cleanup
