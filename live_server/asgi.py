"""uvicorn live_server.asgi:app --host 0.0.0.0 --port 8002

The WebSocket side of live editing. The frontend's nginx routes /api/notes/<id>/live/ws here; everything
else (including the POST /live polling fallback) stays on gunicorn.
"""
import logging

from .hub import build

logging.basicConfig(level=logging.INFO, format="[live] %(levelname)s %(name)s %(message)s")

app = build()
