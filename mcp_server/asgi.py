"""uvicorn mcp_server.asgi:app --host 0.0.0.0 --port 8001"""
import logging

from .app import build, start_heartbeat

# uvicorn only configures its own loggers; send ours (access lines, tool calls, errors) to stdout too.
logging.basicConfig(level=logging.INFO, format="[mcp] %(levelname)s %(name)s %(message)s")

app = build()
start_heartbeat(app.flask_app)
