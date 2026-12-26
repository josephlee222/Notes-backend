import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from app.mcp_proxy import McpHostProxy


def test_mcp_host_is_forwarded():
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["host"] = self.headers["Host"]
            seen["auth"] = self.headers["Authorization"]
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer resource_metadata="x"')
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()

    def inner(environ, start_response):
        start_response("200 OK", [])
        return [b"flask"]

    proxy = McpHostProxy(inner, "notes-mcp.example", srv.server_port)
    from werkzeug.test import Client

    c = Client(proxy)
    r = c.post("/mcp?x=1", data=b'{"a":1}', headers={"Host": "notes-mcp.example", "Authorization": "Bearer t",
                                                       "Content-Type": "application/json"})
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"].startswith("Bearer")
    assert r.data == b"{}"
    assert seen == {"path": "/mcp?x=1", "host": "notes-mcp.example", "auth": "Bearer t", "body": b'{"a":1}'}
    assert c.get("/api/health", headers={"Host": "notes-api.example"}).data == b"flask"
    srv.server_close()


def test_mcp_host_down_gives_503():
    proxy = McpHostProxy(lambda e, s: [], "m.example", 1)
    from werkzeug.test import Client

    r = Client(proxy).post("/mcp", headers={"Host": "m.example"})
    assert r.status_code == 503 and r.headers["Retry-After"]


def test_no_streams_and_no_big_bodies():
    """What would keep a web server thread busy, or its memory full, is answered at once."""
    from werkzeug.test import Client

    asked = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(len(self.rfile.read(int(self.headers["Content-Length"] or 0))))
            self.send_response(200 if self.headers["Authorization"] == "Bearer good" else 401)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8" if self.path == "/mcp?stream"
                             else "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(McpHostProxy(None, "m.example", srv.server_port, signed_in=lambda t: t == "good"))
    host = {"Host": "m.example"}
    for method in ("get", "head", "delete", "put"):
        r = getattr(c, method)("/mcp", headers=host)
        assert r.status_code == 405 and r.headers["Allow"] == "POST"
    r = c.post("/mcp?stream", data=b"{}", headers={**host, "Authorization": "Bearer good"})
    assert r.status_code == 405 and r.headers["Allow"] == "POST"  # a stream from the MCP server is never passed on
    assert asked == [2]

    def post(size, token=None):
        return c.post("/mcp", data=b"x" * size, headers={**host, **({"Authorization": f"Bearer {token}"} if token else {})})
    small, big = 64 * 1024, 16 * 1024 * 1024
    assert post(small + 1, "good").status_code == 200 and post(big, "good").status_code == 200
    assert post(big + 1, "good").status_code == 413 and post(big + 1).status_code == 413
    # The MCP server's own 401 is what has an app whose token ran out get a new one, so it is asked, without the body.
    assert post(small).status_code == 401
    assert post(small + 1).status_code == 401 and post(big, "ran-out").status_code == 401
    assert asked == [2, small + 1, big, small, 0, 0]
    srv.shutdown()
    srv.server_close()
