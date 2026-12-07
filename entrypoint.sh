#!/bin/sh
set -e
mkdir -p "${DATA_DIR:-/data}/uploads"
flask db upgrade
flask bootstrap-admin
flask worker &
exec gunicorn --bind "0.0.0.0:${PORT:-5000}" --workers "${WEB_WORKERS:-2}" --threads "${WEB_THREADS:-4}" \
  --access-logfile - wsgi:app
