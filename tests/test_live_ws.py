"""Live editing over WebSocket (live_server/): pushes, mixing with polling editors, access checks."""
import base64
import json
import time
import uuid

import pytest
from pycrdt import Doc, Text
from starlette.testclient import TestClient

from app.extensions import db
from app.live import COMPACT_AFTER
from app.models import NoteCollaborator, User
from live_server.hub import build

from .test_live import Ed, _note, _reg


@pytest.fixture
def ws_app(app, tmp_path):
    app.config["LIVE_TICK_SECONDS"] = 0.05
    app.config["LIVE_WAKE_DIR"] = str(tmp_path / "wake")
    return build(app)


class WsEd:
    """A WebSocket editor, like the web app's."""

    def __init__(self, tc, h, nid):
        self.tc = tc
        self.ws_cm = tc.websocket_connect(f"/api/notes/{nid}/live/ws")
        self.ws = self.ws_cm.__enter__()
        self.id = uuid.uuid4().hex
        self.ws.send_text(json.dumps({"type": "auth", "token": h["Authorization"][7:], "client": self.id}))
        assert self.recv()["type"] == "ready"
        self.doc, self.since, self.session, self.pending, self.peers, self.n = Doc(), None, None, [], [], 0

    def close(self):
        # Like a browser closing the socket: say goodbye, then let the server finish its clean-up before the
        # test client tears the session down. TestClient cancels the server's task right after sending the
        # disconnect, which would otherwise race the server's "leave" (and leave the editor in the presence
        # list until it goes stale).
        before = self.tc.get("/healthz").json()["connections"]
        self.ws.close(1000)
        end = time.time() + 3
        while self.tc.get("/healthz").json()["connections"] >= before and time.time() < end:
            time.sleep(0.01)
        self.ws_cm.__exit__(None, None, None)

    @property
    def text(self):
        return str(self.doc.get("content", type=Text))

    def type(self, at, s):
        sv = self.doc.get_state()
        self.doc.get("content", type=Text).insert(len(self.text[:at].encode()), s)
        self.pending.append(base64.b64encode(self.doc.get_update(sv)).decode())

    def recv(self):
        return json.loads(self.ws.receive_text())

    def apply(self, j):
        if j.get("state"):
            if j.get("reset") or (self.session and self.session != j["session"]):
                self.doc = Doc()
            self.doc.apply_update(base64.b64decode(j["state"]))
        for u in j.get("updates") or []:
            self.doc.apply_update(base64.b64decode(u))
        self.since, self.session = max(self.since or 0, j["since"]), j["session"]

    def exchange(self, ok=True, **extra):
        self.n += 1
        body = {"since": self.since, "session": self.session, "updates": self.pending, **extra}
        self.ws.send_text(json.dumps({"type": "exchange", "id": self.n, "body": body}))
        while True:
            m = self.handle(self.recv())
            if m["type"] == "exchange" and m["id"] == self.n:
                break
        assert m["ok"] is ok, m
        if ok:
            self.pending = []
            self.apply(m["res"])
            self.peers = m["res"].get("peers", self.peers)
        return m

    def handle(self, m):
        if m["type"] == "push":
            self.apply(m)
        elif m["type"] == "peers":
            self.peers = m["peers"]
        return m

    def wait(self, pred, kind=None, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            m = self.handle(self.recv())
            if (kind is None or m["type"] == kind) and pred(m):
                return m
        raise AssertionError("timed out")


def test_push_reaches_other_ws_editor_without_polling(app, client, user_h, ws_app):
    nid = _note(client, user_h, "hello")
    with TestClient(ws_app) as tc:
        a, b = WsEd(tc, user_h, nid), WsEd(tc, user_h, nid)
        a.exchange()
        b.exchange()
        a.type(5, " world")
        a.exchange()
        b.wait(lambda m: True, "push")
        assert b.text == "hello world"
        # b's own updates come back to a, and are never echoed to b itself.
        b.type(0, ">")
        b.exchange()
        a.wait(lambda m: a.text == ">hello world", "push")
        a.close(), b.close()
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == ">hello world"


def test_ws_and_polling_editors_share_one_document(app, client, user_h, ws_app):
    nid = _note(client, user_h, "abc")
    with TestClient(ws_app) as tc:
        w = WsEd(tc, user_h, nid)
        w.exchange()
        p = Ed(client, user_h, nid)
        p.poll()
        p.type(3, "-poll")
        p.poll()
        w.wait(lambda m: w.text == "abc-poll", "push")
        w.type(0, "ws-")
        w.exchange()
        p.poll()
        assert p.text == "ws-abc-poll"
        # Each sees the other in the presence list.
        assert [x["client"] for x in p.poll()["peers"]] == [w.id]
        if not w.peers:  # joined after the list was last looked at: it comes with the next look, within a second
            w.wait(lambda m: w.peers, "peers")
        assert [x["client"] for x in w.peers] == [p.id]
        w.close()
        end = time.time() + 3  # the server drops a closed editor from the presence list right away
        while p.poll()["peers"] and time.time() < end:
            time.sleep(0.05)
        assert p.poll()["peers"] == []


def test_auth_is_required(app, client, user_h, ws_app):
    nid = _note(client, user_h)
    with TestClient(ws_app) as tc:
        with tc.websocket_connect(f"/api/notes/{nid}/live/ws") as ws:
            ws.send_text(json.dumps({"type": "auth", "token": "nope", "client": "x" * 16}))
            with pytest.raises(Exception) as e:
                ws.receive_text()
            assert getattr(e.value, "code", None) == 4401


def test_exchange_errors_match_polling(app, client, user_h, ws_app):
    nid = _note(client, user_h)
    bob = _reg(client, "bob")
    with TestClient(ws_app) as tc:
        b = WsEd(tc, bob, nid)
        m = b.exchange(ok=False)
        assert m["status"] == 404
        b.close()


def test_lost_access_closes_the_socket(app, client, user_h, ws_app):
    nid = _note(client, user_h, "shared")
    bob = _reg(client, "bob")
    assert client.post(f"/api/notes/{nid}/collaborators", headers=user_h,
                       json={"username": "bob", "permission": "edit"}).status_code in (200, 201)
    with TestClient(ws_app) as tc:
        b = WsEd(tc, bob, nid)
        b.exchange()
        assert b.text == "shared"
        with app.app_context():
            NoteCollaborator.query.filter_by(note_id=nid).delete()
            db.session.commit()
        with pytest.raises(Exception) as e:
            b.wait(lambda m: False, timeout=8)
        b.close()
        assert getattr(e.value, "code", None) == 4403


def test_outside_edit_is_folded_in(app, client, user_h, ws_app):
    nid = _note(client, user_h, "one")
    with TestClient(ws_app) as tc:
        w = WsEd(tc, user_h, nid)
        w.exchange()
        note = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
        assert client.put(f"/api/notes/{nid}", headers=user_h,
                          json={"title": "T", "content": "one two", "base_content": "one"}).status_code == 200
        w.wait(lambda m: True, "stale")
        w.exchange()
        assert w.text == "one two"
        w.close()


def test_compaction_sends_whole_state(app, client, user_h, ws_app):
    nid = _note(client, user_h, "")
    with TestClient(ws_app) as tc:
        a, b = WsEd(tc, user_h, nid), WsEd(tc, user_h, nid)
        a.exchange()
        b.exchange()
        for i in range(COMPACT_AFTER + 5):
            a.type(len(a.text), "x")
            a.exchange()
        b.wait(lambda m: b.text == "x" * (COMPACT_AFTER + 5), "push", timeout=10)
        a.close(), b.close()


def test_view_only_editor_gets_pushes_but_cannot_write(app, client, user_h, ws_app):
    nid = _note(client, user_h, "read me")
    bob = _reg(client, "bob")
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    with TestClient(ws_app) as tc:
        owner, viewer = WsEd(tc, user_h, nid), WsEd(tc, bob, nid)
        owner.exchange()
        assert viewer.exchange()["res"]["permission"] == "view"
        owner.type(7, "!")
        owner.exchange()
        viewer.wait(lambda m: viewer.text == "read me!", "push")
        viewer.type(0, "no ")
        assert viewer.exchange(ok=False)["status"] == 403
        owner.close(), viewer.close()
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == "read me!"


def test_change_from_another_process_is_pushed_at_once(app, client, user_h, ws_app):
    """gunicorn (polling editors) wakes the live server over UDP instead of waiting for its regular check."""
    import os
    import socket

    from app import live_wake

    app.config["LIVE_TICK_SECONDS"] = 30  # only a wake-up can deliver within the test
    ws_app.state.hub.tick = 30
    nid = _note(client, user_h, "abc")
    with TestClient(ws_app) as tc:
        w = WsEd(tc, user_h, nid)
        w.exchange()
        p = Ed(client, user_h, nid)
        p.poll()
        p.type(3, "!")
        p.poll()
        with app.app_context():
            ports = [int(n.split("-")[1]) for n in os.listdir(live_wake.wake_dir())]
        assert ports
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # as if from another process
        t0 = time.time()
        for port in ports:
            other.sendto(nid.encode(), ("127.0.0.1", port))
        w.wait(lambda m: w.text == "abc!", "push", timeout=3)
        assert time.time() - t0 < 2
        other.close()
        w.close()
