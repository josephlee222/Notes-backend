"""uvicorn mcp_server.asgi:app --host 0.0.0.0 --port 8001"""
from .app import build, start_heartbeat

app = build()
start_heartbeat(app.flask_app)
