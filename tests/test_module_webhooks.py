"""Webhooks of custom modules (app/modules/custom/webhooks.py), sent to a real receiver on this machine."""
import base64
import hashlib
import hmac
import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import safe_http
from app.extensions import db
from app.models import ModuleAudit, ModuleDelivery, ModuleHook, utcnow
from app.modules.custom import rpc, webhooks

from .test_custom_modules import app, install, manifest, me_module, package  # noqa: F401
from .test_module_rpc import allow


@pytest.fixture
def receiver():
    """A server that keeps what it is sent and answers with `status`."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            srv.got.append((dict(self.headers), body))
            status = srv.answers.pop(0) if srv.answers else srv.status
            self.send_response(status)
            if status == 302:
                self.send_header("Location", srv.url + "/elsewhere")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.got, srv.answers, srv.status, srv.url = [], [], 200, f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def hooked(url, include="note", perms=("notes.read", "webhooks"), **kw):
    hook = {"url": f"{url}/hook", "include": include, **({"events": kw.pop("events")} if "events" in kw else {})}
    return manifest(permissions=list(perms), webhook=hook, **kw)


@pytest.fixture
def board(client, admin_h, user_h, app, receiver):
    rpc.reset_limits()
    app.config["MODULE_WEBHOOK_ALLOW_PRIVATE"] = True
    r = install(client, admin_h, package(hooked(receiver.url)))
    assert r.status_code == 201, r.get_json()
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h)
    return receiver


def run(app, after=11):
    """What the worker does `after` seconds from now."""
    with app.app_context():
        return webhooks.deliver_due(utcnow() + timedelta(seconds=after))


def waiting(app):
    with app.app_context():
        return [(d.kind, d.rev, d.attempts) for d in ModuleDelivery.query.order_by(ModuleDelivery.id)]


def new_note(client, h, **kw):
    return client.post("/api/notes", headers=h, json={"title": "Plan", "content": "text", **kw}).get_json()


def bodies(receiver):
    return [json.loads(b) for _, b in receiver.got]


def test_signed_message_with_the_note(client, admin_h, user_h, app, board):
    n = new_note(client, user_h, tags=["Work"])
    assert run(app, after=0) == 0 and board.got == []  # not yet: more edits may follow
    assert run(app) == 1 and waiting(app) == []
    (headers, body), = board.got
    msg = json.loads(body)
    assert msg["type"] == "note.created" and msg["data"]["module"] == "kanban"
    assert msg["data"]["note"]["id"] == n["id"] and msg["data"]["note"]["content"] == "text"
    assert msg["data"]["note"]["tags"] == ["Work"]
    assert "alice" not in body.decode() and len(msg["data"]["person"]) == 24
    # Checked the way a receiver does (Standard Webhooks).
    hook = client.get("/api/admin/modules/kanban/webhook", headers=admin_h).get_json()
    key = base64.b64decode(hook["secret"].removeprefix("whsec_"))
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    assert headers["webhook-signature"] == "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    assert hook["last_ok_at"] and hook["last_error"] is None and hook["waiting"] == 0
    with app.app_context():
        a = ModuleAudit.query.one()
        assert (a.method, a.kind, a.outcome, a.note_id) == ("webhook", "hook", "ok", n["id"])


def test_edits_join_into_one_message(client, user_h, app, board):
    n = new_note(client, user_h)
    for i in range(5):
        client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": f"v{i}"})
    assert waiting(app) == [("created", 6, 0)]
    run(app)
    assert [b["type"] for b in bodies(board)] == ["note.created"]
    assert bodies(board)[0]["data"]["note"]["content"] == "v4"
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "later"})
    client.delete(f"/api/notes/{n['id']}", headers=user_h)
    run(app)
    assert bodies(board)[1]["type"] == "note.deleted" and bodies(board)[1]["data"]["note"] == {"id": n["id"]}


def test_constant_editing_cant_put_it_off_forever(client, user_h, app, board):
    n = new_note(client, user_h)
    with app.app_context():
        d = ModuleDelivery.query.one()
        d.latest_at = utcnow() + timedelta(seconds=3)
        db.session.commit()
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "again"})
    assert run(app, after=4) == 1 and len(board.got) == 1


def test_failures_are_tried_again_then_given_up(client, admin_h, user_h, app, board, monkeypatch):
    monkeypatch.setattr(webhooks, "RETRY_AFTER", (30, 60))
    board.status = 500
    n = new_note(client, user_h)
    run(app)
    hook = client.get("/api/admin/modules/kanban/webhook", headers=admin_h).get_json()
    assert hook["last_error"] == "Answered with status 500" and hook["waiting"] == 1
    assert run(app, after=20) == 0  # waits its 30 seconds
    # A change meanwhile joins it and doesn't bring it forward.
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "newer"})
    assert run(app, after=20) == 0
    board.answers = [200]
    assert run(app, after=31) == 1 and waiting(app) == []
    assert bodies(board)[1]["data"]["note"]["content"] == "newer"
    assert client.get("/api/admin/modules/kanban/webhook", headers=admin_h).get_json()["last_error"] is None
    # The same message keeps its id when it is tried again; three failures end it.
    board.got.clear()
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "last"})
    for _ in range(4):
        run(app, after=100)
    assert len(board.got) == 3 and len({h["webhook-id"] for h, _ in board.got}) == 1
    assert waiting(app) == []
    with app.app_context():
        assert [a.outcome for a in ModuleAudit.query.order_by(ModuleAudit.id)] == ["ok", "error"]


def test_redirects_arent_followed_and_gone_ends_it(client, user_h, app, board):
    new_note(client, user_h)
    board.answers = [302, 410]
    run(app)
    assert len(board.got) == 1 and waiting(app) == [("created", 1, 1)]
    run(app, after=31)
    assert len(board.got) == 2 and waiting(app) == []


def test_a_receiver_in_trouble_gets_one_try_a_refused_note_doesnt_hold_up_the_rest(client, user_h, app, board):
    for i in range(3):
        new_note(client, user_h, title=str(i))
    board.status = 503
    run(app)
    assert len(board.got) == 1 and sorted(a for *_, a in waiting(app)) == [0, 0, 1]
    board.got.clear()
    board.status, board.answers = 200, [400]
    run(app, after=31)
    assert len(board.got) == 3 and len(waiting(app)) == 1


@pytest.fixture
def other(client, admin_h, user_h, app, board):
    """A second module with a webhook, "Other", at an address of the test's choice."""
    def start(url):
        r = install(client, admin_h, package(manifest(id="other", name="Other", permissions=["webhooks"], webhook={"url": url})))
        assert r.status_code == 201, r.get_json()
        client.put("/api/admin/modules/other", headers=admin_h, json={"policy": "default_on"})
        allow(client, user_h, "other")
    return start


def test_trouble_with_one_message_is_its_own(client, admin_h, user_h, app, board, other, monkeypatch):
    """Whatever goes wrong with a message, the others go out once, and their results are kept."""
    other("http://localhost:1/x")
    real, bad = safe_http.post, new_note(client, user_h, title="Odd")
    good = new_note(client, user_h, title="Fine")

    def post(url, body, *a, **k):
        if "localhost:1" in url:
            raise ValueError("Port out of range 0-65535")
        return real(url, body, *a, **k)
    monkeypatch.setattr(safe_http, "post", post)
    data = webhooks._data
    monkeypatch.setattr(webhooks, "_data", lambda row, *a: 1 / 0 if row.note_id == bad["id"] else data(row, *a))
    assert run(app) == 4
    assert [b["data"]["note"]["title"] for b in bodies(board)] == ["Fine"]
    with app.app_context():
        assert sorted((d.module_id, d.note_id == bad["id"], d.attempts) for d in ModuleDelivery.query) == \
            [("kanban", True, 1), ("other", False, 1), ("other", True, 1)]
        # (The good one is told in its history, once.)
        assert [(a.module_id, a.note_id, a.outcome) for a in ModuleAudit.query] == [("kanban", good["id"], "ok")]
    # The test button says so, too, instead of an internal error.
    r = client.post("/api/admin/modules/other/webhook/test", headers=admin_h)
    assert r.status_code == 200 and r.get_json()["ok"] is False and "log" in r.get_json()["error"]
    # And when the cause is gone, what waited is sent.
    monkeypatch.setattr(webhooks, "_data", data)
    run(app, after=31)
    assert [b["data"]["note"]["title"] for b in bodies(board)] == ["Fine", "Odd"]


def test_results_that_cant_be_kept_are_one_modules_own(client, user_h, app, board, other, monkeypatch):
    other(f"{board.url}/other")
    new_note(client, user_h)
    keep = webhooks._note_results
    monkeypatch.setattr(webhooks, "_note_results", lambda mid, *a: 1 / 0 if mid == "other" else keep(mid, *a))
    run(app)
    assert len(board.got) == 2
    with app.app_context():
        assert [d.module_id for d in ModuleDelivery.query] == ["other"]


def test_a_slow_receiver_lets_the_others_go_on(client, user_h, app, board, monkeypatch):
    """It gets a turn like everyone, and what is left goes to the back of the line."""
    monkeypatch.setattr(webhooks, "TURN", 0)
    for i in range(3):
        new_note(client, user_h, title=str(i))
    for sent in (1, 2, 3):
        run(app, after=0 if sent > 1 else 11)
        assert len(board.got) == sent and [a for *_, a in waiting(app)] == [0] * (3 - sent)
    assert sorted(b["data"]["note"]["title"] for b in bodies(board)) == ["0", "1", "2"]


def test_a_change_while_sending_is_sent_too(client, user_h, app, board, monkeypatch):
    n = new_note(client, user_h)
    real = webhooks._send

    def slow(message, allow_private):
        client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "during"})
        return real(message, allow_private)
    monkeypatch.setattr(webhooks, "_send", slow)
    run(app)
    monkeypatch.setattr(webhooks, "_send", real)
    assert len(waiting(app)) == 1
    run(app)
    assert bodies(board)[-1]["data"]["note"]["content"] == "during" and waiting(app) == []


def test_only_with_consent_and_while_on(client, admin_h, user_h, app, board):
    new_note(client, admin_h)  # never agreed
    assert waiting(app) == []
    new_note(client, user_h)
    client.put("/api/modules/kanban", headers=user_h, json={"enabled": False})
    new_note(client, user_h)
    assert len(waiting(app)) == 1
    run(app)
    assert board.got == [] and waiting(app) == []  # turned off before it was sent
    client.put("/api/modules/kanban", headers=user_h, json={"enabled": True})
    allow(client, user_h, on=False)
    new_note(client, user_h)
    assert waiting(app) == []


def test_another_host_or_more_content_asks_again(client, admin_h, user_h, app, board):
    entry = me_module(client, user_h, "kanban")["custom"]
    host = board.url.removeprefix("http://")
    assert entry["permissions"] == entry["granted"] == ["notes.read", f"webhooks:note:{host}"]
    install(client, admin_h, package(hooked("http://localhost:1", version="1.1.0")))
    entry = me_module(client, user_h, "kanban")["custom"]
    assert "webhooks:note:localhost:1" in entry["permissions"] and entry["granted"] != entry["permissions"]
    new_note(client, user_h)
    assert waiting(app) == []
    # Back to the version they agreed to: it works again, with the same secret.
    with app.app_context():
        secret = ModuleHook.query.one().secret
    client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h)
    new_note(client, user_h)
    assert len(waiting(app)) == 1
    with app.app_context():
        assert ModuleHook.query.one().secret == secret


def test_ids_only_locked_notes_and_shared_notes(client, admin_h, user_h, app, board):
    r = client.post("/api/auth/register", json={"username": "bob", "password": "secret1"})
    bob_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    allow(client, bob_h)
    n = new_note(client, user_h, title="Shared")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    run(app)
    assert [b["type"] for b in bodies(board)] == ["note.created"] * 2  # one for each of them
    assert len({b["data"]["person"] for b in bodies(board)}) == 2
    assert {b["data"]["note"]["permission"] for b in bodies(board)} == {"owner", "view"}
    # Taken away before the next message: bob's says it is gone, without its text.
    board.got.clear()
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "private now"})
    client.delete(f"/api/notes/{n['id']}/collaborators/{r.get_json()['user']['id']}", headers=user_h)
    run(app)
    kinds = {b["type"]: b["data"]["note"] for b in bodies(board)}
    assert kinds["note.deleted"] == {"id": n["id"]} and kinds["note.updated"]["content"] == "private now"
    # A locked note goes without title and text.
    board.got.clear()
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"locked": True})
    run(app)
    note = bodies(board)[0]["data"]["note"]
    assert note["locked"] is True and note["title"] is None and "content" not in note
    # include: ids says only which note.
    board.got.clear()
    install(client, admin_h, package(hooked(board.url, include="ids", perms=["webhooks"], version="2.0.0",
                                            events=["note.updated"])))
    allow(client, user_h)
    new_note(client, user_h)  # not an event it wants
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"locked": False})
    run(app)
    msg, = bodies(board)
    assert set(msg["data"]["note"]) == {"id", "updated_at"}


def test_test_message_new_secret_and_removal(client, admin_h, user_h, app, board):
    url = "/api/admin/modules/kanban/webhook"
    assert client.get(url, headers=user_h).status_code == 403
    assert client.post(f"{url}/test", headers=admin_h).get_json() == {"ok": True, "error": None}
    assert bodies(board)[0] == {"type": "webhook.test", "timestamp": bodies(board)[0]["timestamp"],
                                "data": {"module": "kanban"}}
    board.status = 404
    assert client.post(f"{url}/test", headers=admin_h).get_json() == {"ok": False, "error": "Answered with status 404"}
    old = client.get(url, headers=admin_h).get_json()["secret"]
    new = client.post(f"{url}/secret", headers=admin_h).get_json()["secret"]
    assert new != old and new.startswith("whsec_")
    listed = next(m for m in client.get("/api/admin/modules", headers=admin_h).get_json() if m["id"] == "kanban")
    assert listed["custom"]["webhook"]["url"].endswith("/hook") and "secret" not in listed["custom"]["webhook"]
    new_note(client, user_h)
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    assert client.get(url, headers=admin_h).status_code == 404
    with app.app_context():
        assert ModuleHook.query.count() == 0 and ModuleDelivery.query.count() == 0


@pytest.mark.parametrize("change, says", [
    ({"webhook": None}, "go together"),
    ({"permissions": ["notes.read"]}, "go together"),
    ({"webhook": "https://a.example"}, "object"),
    ({"webhook": {"url": "http://hooks.example.com/x"}}, "https address"),
    ({"webhook": {"url": "https://user@hooks.example.com/"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com/a#b"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com/a b"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com:99999/x"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com:0/x"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com/x\n"}}, "https address"),
    ({"webhook": {"url": "https://hooks.example.com/", "events": ["note.read"]}}, "events"),
    ({"webhook": {"url": "https://hooks.example.com/", "events": []}}, "events"),
    ({"webhook": {"url": "https://hooks.example.com/", "include": "all"}}, "include"),
    ({"webhook": {"url": "https://hooks.example.com/", "include": "note"}, "permissions": ["webhooks"]}, "notes.read"),
])
def test_bad_manifests(client, admin_h, change, says):
    m = manifest(permissions=["notes.read", "webhooks"], webhook={"url": "https://hooks.example.com/notes"})
    m.update(change)
    r = install(client, admin_h, package({k: v for k, v in m.items() if v is not None}))
    assert r.status_code == 422 and says in r.get_json()["error"], r.get_json()


def test_only_public_addresses(monkeypatch):
    for host in ("127.0.0.1", "localhost", "10.0.0.5", "169.254.169.254", "192.168.1.1", "100.64.0.1", "::1",
                 "::ffff:10.0.0.1", "64:ff9b::a00:1", "0.0.0.0", "224.0.0.1"):
        with pytest.raises(safe_http.Refused, match="public address"):
            safe_http.resolve(host, 443)
    assert safe_http.resolve("1.1.1.1", 443) == "1.1.1.1"
    # One private address among public ones is enough to refuse.
    monkeypatch.setattr(safe_http.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", ("10.0.0.1", 443))])
    with pytest.raises(safe_http.Refused):
        safe_http.resolve("hooks.example.com", 443)
    with pytest.raises(safe_http.Refused, match="https"):
        safe_http.post("http://1.1.1.1/", b"", {})
