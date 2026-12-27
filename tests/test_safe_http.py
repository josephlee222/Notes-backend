"""Fetching addresses strangers chose (app/safe_http.get, the AI sign-in page): short, few at a time, no redirects."""
import json
import socket
import threading
import time

import pytest

from app import oauth, safe_http


class Server:
    """A raw server on this machine: `answer(connection)` runs in a thread of its own for each connection."""

    def __init__(self, answer):
        self.answer, self.requests, self.closed = answer, [], threading.Event()
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        try:
            self.requests.append(conn.recv(65536).decode())
            self.answer(conn)
        except OSError:  # the other side hung up
            self.closed.set()
        finally:
            conn.close()


@pytest.fixture
def server():
    made = []

    def start(answer):
        made.append(Server(answer))
        return made[-1]
    oauth._cimd_failed.clear()
    yield start
    for s in made:
        s.sock.close()
    oauth._cimd_failed.clear()


def text(body, status="200 OK", *headers):
    head = "".join(f"{h}\r\n" for h in (f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", *headers))
    return (head + "\r\n" + body).encode()


def drip(conn, start=b""):
    """One byte at a time, for ever: a read timeout alone never ends this."""
    conn.sendall(start)
    while True:
        conn.sendall(b"x")
        time.sleep(0.05)


def slots_free():
    """How many get() requests could start now."""
    taken = 0
    while safe_http._gets.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        safe_http._gets.release()
    return taken


def wait_for(check, seconds=3):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    return check()


OK = b"HTTP/1.1 200 OK\r\n"


@pytest.mark.parametrize("start", [b"", OK + b"X-Slow: ", OK + b"Content-Length: 9999\r\n\r\n", OK + b"\r\n"],
                         ids=["status line", "headers", "body", "body of unknown length"])
def test_dripping_server_is_cut_off(server, start):
    s = server(lambda conn: drip(conn, start))
    began = time.monotonic()
    with pytest.raises(safe_http.Refused, match="didn't answer within 0.5"):
        safe_http.get(s.url, {}, timeout=0.5, allow_private=True)
    assert time.monotonic() - began < 1
    assert s.closed.wait(3)  # the connection is gone too, and with it the thread and its place
    assert wait_for(lambda: slots_free() == 2)


@pytest.mark.parametrize("start", [OK + b"Content-Length: 9999\r\n\r\n", OK + b"\r\n",
                                   OK + b"Transfer-Encoding: chunked\r\n\r\n"], ids=["body", "unknown length", "chunked"])
def test_a_post_is_over_with_the_status(server, start):
    """What a webhook's or push receiver writes after that doesn't matter, so nobody waits for it."""
    s = server(lambda conn: drip(conn, start))
    began = time.monotonic()
    answer = safe_http.post(s.url, b"{}", {}, timeout=5, allow_private=True)
    assert (answer.status, answer.body) == (200, b"") and time.monotonic() - began < 1
    assert s.closed.wait(3)


def test_slow_name_lookup_has_the_same_deadline(monkeypatch):
    go = threading.Event()

    def lookup(*a, **k):
        go.wait(5)
        raise OSError
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lookup)
    began = time.monotonic()
    for _ in range(2):
        with pytest.raises(safe_http.Refused, match="didn't answer"):
            safe_http.get("https://slow.example/", {}, timeout=0.2)
    assert time.monotonic() - began < 1
    # A lookup can't be stopped, so it keeps its place until it ends: never more than two at once.
    with pytest.raises(safe_http.Busy):
        safe_http.get("https://slow.example/", {}, timeout=0.2)
    go.set()
    assert wait_for(lambda: slots_free() == 2)


def test_redirects_arent_followed_and_size_is_limited(server):
    inside = server(lambda conn: conn.sendall(text("secret")))
    s = server(lambda conn: conn.sendall(text("", "302 Found", f"Location: {inside.url}/admin")))
    assert safe_http.get(s.url, {}, allow_private=True).status == 302
    assert not inside.requests
    big = server(lambda conn: conn.sendall(text("x" * 2000)))
    assert len(safe_http.get(big.url, {}, max_bytes=2000, allow_private=True).body) == 2000
    with pytest.raises(safe_http.Refused, match="too large"):
        safe_http.get(big.url, {}, max_bytes=1999, allow_private=True)
    assert slots_free() == 2


@pytest.mark.parametrize("url", ["https://127.0.0.1/x", "https://localhost/x", "http://1.1.1.1/", "https://h:99999/",
                                 "https://[::1", "https://", "https://exa mple/"])
def test_bad_addresses(url):
    with pytest.raises(safe_http.Refused):
        safe_http.get(url, {}, timeout=1)
    assert slots_free() == 2


def test_check_public(monkeypatch):
    for url in ("http://1.1.1.1/x", "https://10.0.0.1/x", "https://localhost/x", "ftp://1.1.1.1"):
        with pytest.raises(safe_http.Refused):
            safe_http.check_public(url)
    safe_http.check_public("https://1.1.1.1/x")

    def nothing(*a, **k):
        raise OSError
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", nothing)
    safe_http.check_public("https://push.example/x")  # DNS trouble turns nobody away


# ---- the AI sign-in page -------------------------------------------------------------------------------------------

def ask(client, url, ip="198.51.100.1"):
    return client.get("/oauth/authorize", query_string={"client_id": url}, headers={"CF-Connecting-IP": ip})


def test_authorize_with_a_dripping_address(app, client, server, monkeypatch):
    app.config["OAUTH_CIMD_ALLOW_PRIVATE"] = True
    real = safe_http.get
    monkeypatch.setattr(safe_http, "get", lambda *a, **k: real(*a, **{**k, "timeout": 0.5}))
    s = server(drip)
    began = time.monotonic()
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(ask(app.test_client(), f"{s.url}/{i}").status_code))
               for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert time.monotonic() - began < 2
    assert sorted(results) == [400, 400] + [503] * 6  # two were tried, the others told to come back


def test_failed_address_isnt_asked_again_at_once(app, client, server, monkeypatch):
    app.config["OAUTH_CIMD_ALLOW_PRIVATE"] = True
    s = server(lambda conn: conn.sendall(text("nothing here", "404 Not Found")))
    assert ask(client, s.url).status_code == 400 and ask(client, s.url).status_code == 400
    assert len(s.requests) == 1
    now = time.monotonic()
    monkeypatch.setattr(oauth.time, "monotonic", lambda: now + 61)
    ask(client, s.url)
    assert len(s.requests) == 2


def test_authorize_is_limited_per_address(app, client, server):
    app.config.update(OAUTH_CIMD_ALLOW_PRIVATE=True, OAUTH_MAX_PER_MINUTE=3)
    s = server(lambda conn: conn.sendall(text("{}")))
    assert [ask(client, f"{s.url}/{i}").status_code for i in range(4)] == [400, 400, 400, 429]
    assert ask(client, f"{s.url}/9", ip="198.51.100.2").status_code == 400


def test_metadata_document(app, server):
    doc = {}
    s = server(lambda conn: conn.sendall(text(json.dumps(doc))))
    doc.update(client_id=s.url + "/app.json?v=1", client_name="App", redirect_uris=["https://app.example/cb"])
    app.config["OAUTH_CIMD_ALLOW_PRIVATE"] = True
    with app.app_context():
        assert oauth.fetch_cimd(s.url + "/app.json?v=1") == doc
        assert s.requests[0].startswith("GET /app.json?v=1 HTTP/1.1") and "notes-oauth/1" in s.requests[0]
        with pytest.raises(oauth.OAuthError, match="does not match"):
            oauth.fetch_cimd(s.url + "/other.json")


def test_a_known_app_signs_in_while_others_are_fetched(app, server, monkeypatch):
    """Its document is read again once a day, but two slow strangers must not keep a connected app out."""
    app.config["OAUTH_CIMD_ALLOW_PRIVATE"] = True
    doc = {}
    s = server(lambda conn: conn.sendall(text(json.dumps(doc))))
    doc.update(client_id=s.url + "/app.json", client_name="App", redirect_uris=["https://app.example/cb"])
    with app.test_request_context():
        client = oauth.get_client(doc["client_id"])
        client.fetched_at -= 2 * oauth.CIMD_TTL
        asked, get = client.fetched_at, safe_http.get

        def busy(*a, **k):
            raise safe_http.Busy
        monkeypatch.setattr(safe_http, "get", busy)
        assert oauth.get_client(doc["client_id"]).name == "App"
        with pytest.raises(oauth.OAuthError):
            oauth.get_client(s.url + "/new.json")
        monkeypatch.setattr(safe_http, "get", get)
        assert oauth.get_client(doc["client_id"]).fetched_at > asked  # read again as soon as there is room
        # A document that is gone or says something else counts at once.
        client.fetched_at -= 2 * oauth.CIMD_TTL
        doc["client_id"] = "https://other.example/"
        with pytest.raises(oauth.OAuthError):
            oauth.get_client(s.url + "/app.json")
