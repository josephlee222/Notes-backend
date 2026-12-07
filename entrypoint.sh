#!/bin/sh
set -e
mkdir -p "${DATA_DIR:-/data}/uploads"
flask db upgrade
flask bootstrap-admin

# Background workers, restarted automatically if they exit.
supervise() {
  while true; do
    flask worker "$1" || echo "[supervisor] worker $1 exited with $?, restarting in 5s" >&2
    sleep 5
  done
}
supervise main &
supervise slow &

# Real visitor IP (Cloudflare) in access logs; health checks are not logged.
exec gunicorn --bind "0.0.0.0:${PORT:-5000}" --workers "${WEB_WORKERS:-2}" --threads "${WEB_THREADS:-4}" \
  --config gunicorn.conf.py wsgi:app
