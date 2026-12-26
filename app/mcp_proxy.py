"""Forward requests for the MCP host to the MCP server inside the same container.

Coolify routes every domain of an app to one container port, so requests for
notes-mcp.cat2.link arrive at gunicorn on port 5000 like the API's. This WSGI
middleware sends those on to uvicorn on MCP_PORT and returns its answer.

Each request takes one of gunicorn's few threads until it is answered, so nothing here may wait for long: streams
that stay open aren't offered (405), and a large body is only kept for someone who is signed in.
"""
import http.client
import json
from urllib.parse import urlparse

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade"}
MAX_BODY = 16 * 1024 * 1024  # a 10 MB image in base64 fits
SMALL_BODY = 64 * 1024


def _answer(start_response, status, message, *headers):
    start_response(status, [("Content-Type", "application/json"), *headers])
    return [json.dumps({"error": message}).encode()]


class McpHostProxy:
    def __init__(self, app, host, port, timeout=120, path="/mcp", signed_in=lambda token: True):
        self.app = app
        self.host = (host or "").lower()
        self.port = port
        self.timeout = timeout
        self.path = path  # of the MCP endpoint
        self.signed_in = signed_in

    def __call__(self, environ, start_response):
        host = (environ.get("HTTP_HOST") or "").split(":")[0].lower()
        if not self.host or host != self.host:
            return self.app(environ, start_response)
        return self.forward(environ, start_response)

    def _no_stream(self, start_response):
        return _answer(start_response, "405 Method Not Allowed", "This server has no event stream. Use POST.",
                       ("Allow", "POST"))

    def _token_ok(self, environ):
        kind, _, token = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
        return kind.lower() == "bearer" and self.signed_in(token.strip())

    def forward(self, environ, start_response):
        path = environ.get("PATH_INFO") or "/"
        if path == self.path and environ["REQUEST_METHOD"] not in ("POST", "OPTIONS"):
            return self._no_stream(start_response)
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
        if length > MAX_BODY:
            return _answer(start_response, "413 Content Too Large", "Request body too large")
        if length > SMALL_BODY and not self._token_ok(environ):
            # Read, but not kept. The MCP server then answers 401 to the token alone, which has an app whose token ran
            # out (they last an hour) get a new one and send this again.
            while environ["wsgi.input"].read(SMALL_BODY):
                pass
            length = 0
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
            return _answer(start_response, "503 Service Unavailable",
                           "The MCP server is starting or turned off. Try again shortly.", ("Retry-After", "5"))
        if resp.headers.get_content_type() == "text/event-stream":  # the MCP server never sends one; make sure
            conn.close()
            return self._no_stream(start_response)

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
    url = urlparse(cfg.get("MCP_RESOURCE_URL") or "")
    host = url.hostname
    api_host = urlparse(cfg.get("OAUTH_ISSUER") or "").hostname
    if host and host != api_host:
        def signed_in(token):
            from .mcp_auth import verify_access_token
            with flask_app.app_context():
                return verify_access_token(token)[0] is not None

        flask_app.wsgi_app = McpHostProxy(flask_app.wsgi_app, host, cfg.get("MCP_PORT", 8001),
                                          path=url.path or "/mcp", signed_in=signed_in)
