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

    r = Client(proxy).get("/mcp", headers={"Host": "m.example"})
    assert r.status_code == 503
