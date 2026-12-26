#!/bin/sh
set -e
# Not with the public built-in SECRET_KEY.
flask check-config
# A backup prepared with `flask restore-backup` takes the place of the current data here, before anything opens it.
# If it stops half-way, the next start finishes it (app/restore.py).
if [ -f "${DATA_DIR:-/data}/restore/ready.json" ]; then
  flask restore-swap
fi
mkdir -p "${DATA_DIR:-/data}/uploads"
# "heads": the core branch and every module's branch (app/modules/<id>/migrations).
flask db upgrade heads
# Full-text search index: derived from the notes table, so (re)built here rather than in migrations.
flask search-index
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

# MCP server for AI apps (notes-mcp.cat2.link -> port MCP_PORT), restarted if it exits.
# It writes the "mcp" heartbeat that /api/health checks.
supervise_mcp() {
  while true; do
    uvicorn mcp_server.asgi:app --host 0.0.0.0 --port "${MCP_PORT:-8001}" --proxy-headers \
      --forwarded-allow-ips '*' --no-access-log --timeout-graceful-shutdown 10 \
      || echo "[supervisor] mcp server exited with $?, restarting in 5s" >&2
    sleep 5
  done
}
case "$(echo "${MCP_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) echo "[entrypoint] MCP_ENABLED is off; not starting the MCP server" ;;
  *) supervise_mcp & ;;
esac

# Live editing over WebSocket (the web app's nginx routes /api/notes/<id>/live/ws -> port LIVE_PORT),
# restarted if it exits. It writes the "live" heartbeat. Editors fall back to polling while it is down.
supervise_live() {
  while true; do
    uvicorn live_server.asgi:app --host 0.0.0.0 --port "${LIVE_PORT:-8002}" --workers "${LIVE_WORKERS:-2}" --no-access-log \
      --ws websockets --ws-max-size 8388608 --ws-ping-interval 20 --ws-ping-timeout 20 \
      --timeout-graceful-shutdown 5 \
      || echo "[supervisor] live server exited with $?, restarting in 5s" >&2
    sleep 5
  done
}
case "$(echo "${LIVE_WS_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) echo "[entrypoint] LIVE_WS_ENABLED is off; live editors poll" ;;
  *) supervise_live & ;;
esac

# Threads mostly wait (for a slow visitor, for the database), so there are many more of them than processor cores: once
# they are all taken, nobody gets an answer.
# Real visitor IP (Cloudflare) in access logs; health checks are not logged.
exec gunicorn --bind "0.0.0.0:${PORT:-5000}" --workers "${WEB_WORKERS:-2}" --threads "${WEB_THREADS:-16}" \
  --config gunicorn.conf.py wsgi:app
