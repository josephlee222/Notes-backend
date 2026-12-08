"""Forward requests for the MCP host to the MCP server inside the same container.

Coolify routes every domain of an app to one container port, so requests for
notes-mcp.cat2.link arrive at gunicorn on port 5000 like the API's. This WSGI
middleware sends those on to uvicorn on MCP_PORT and returns its answer.
"""
import http.client
from urllib.parse import urlparse

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade"}


class McpHostProxy:
    def __init__(self, app, host, port, timeout=120):
        self.app = app
        self.host = (host or "").lower()
        self.port = port
        self.timeout = timeout

    def __call__(self, environ, start_response):
        host = (environ.get("HTTP_HOST") or "").split(":")[0].lower()
        if not self.host or host != self.host:
            return self.app(environ, start_response)
        return self.forward(environ, start_response)

    def forward(self, environ, start_response):
        path = environ.get("PATH_INFO") or "/"
        if environ.get("QUERY_STRING"):
            path += "?" + environ["QUERY_STRING"]
        headers = {}
        for key, value in environ.items():
            if key.startswith("HTTP_"):
                name = key[5:].replace("_", "-").title()
                if name.lower() not in HOP:
                    headers[name] = value
        if environ.get("CONTENT_TYPE"):
            headers["Content-Type"] = environ["CONTENT_TYPE"]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length) if length else None
        if body is not None:
            headers["Content-Length"] = str(len(body))
        headers.setdefault("X-Forwarded-Proto", environ.get("wsgi.url_scheme", "http"))
        if environ.get("REMOTE_ADDR") and "X-Forwarded-For" not in headers:
            headers["X-Forwarded-For"] = environ["REMOTE_ADDR"]

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            conn.request(environ["REQUEST_METHOD"], path, body=body, headers=headers)
            resp = conn.getresponse()
        except OSError:
            conn.close()
            start_response("503 Service Unavailable", [("Content-Type", "application/json"), ("Retry-After", "5")])
            return [b'{"error":"The MCP server is starting or turned off. Try again shortly."}']

        out = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP]
        start_response(f"{resp.status} {resp.reason}", out)

        def stream():
            try:
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                conn.close()

        return stream()


def wrap(flask_app):
    cfg = flask_app.config
    if not cfg.get("MCP_ENABLED", True):
        return
    host = urlparse(cfg.get("MCP_RESOURCE_URL") or "").hostname
    api_host = urlparse(cfg.get("OAUTH_ISSUER") or "").hostname
    if host and host != api_host:
        flask_app.wsgi_app = McpHostProxy(flask_app.wsgi_app, host, cfg.get("MCP_PORT", 8001))
