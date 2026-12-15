#!/usr/bin/env sh
set -eu

rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 800x600x16 -nolisten tcp &
export DISPLAY=:99

exec gunicorn server:app \
  --bind "0.0.0.0:${PORT:-10000}" \
  --workers 1 \
  --threads 2 \
  --timeout 180
