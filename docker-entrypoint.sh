#!/usr/bin/env sh
set -eu

Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
export DISPLAY=:99

exec gunicorn server:app \
  --bind "0.0.0.0:${PORT:-10000}" \
  --workers 1 \
  --threads 2 \
  --timeout 180
