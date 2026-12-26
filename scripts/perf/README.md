# Backend perf scripts

Measure the API the way production runs it (gunicorn 2 workers x 16 threads, SQLite WAL). Baseline and plan:
"Notes backend optimization plan" (Dec 2026).

    pip install -r requirements.txt httpx
    export DATA_DIR=/tmp/perf-data FLASK_APP=wsgi.py ADMIN_USERNAME=admin ADMIN_PASSWORD=adminpass123
    flask db upgrade heads && flask search-index && flask bootstrap-admin
    gunicorn --bind 127.0.0.1:5000 --workers 2 --threads 16 --config gunicorn.conf.py wsgi:app &
    python scripts/perf/seed.py              # PERF_BIG=300 for a quick run
    python scripts/perf/bench.py             # or: bench.py sync live   (name filters), bench.py --smoke
    python scripts/perf/live.py 50 5000 15   # 50 shared notes x 2 editors, 5 KB each, 15 s
    # Same over WebSocket (needs the live server: uvicorn live_server.asgi:app --port 8002 --workers 2):
    python scripts/perf/live_ws.py 50 2000 15

Environment: PERF_BASE (default http://127.0.0.1:5000), PERF_TOKENS (default /tmp/perf-tokens.json),
PERF_ADMIN / PERF_ADMIN_PASSWORD. CI runs `bench.py --smoke` on a 300-note seed.
