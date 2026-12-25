"""The event socket (live_server/events.py): an open app hears when its notes change, wherever that happens."""
import json
import queue
import threading
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import live_wake
from app.models import User

from .test_live import _note
from .test_live_ws import WsEd, ws_app  # noqa: F401


class Ears:
    """An app listening for changes. Reads on a thread of its own, so a test can also wait for silence."""

    def __init__(self, tc, token):
        self.tc, self.token, self.got, self.code = tc, token, queue.Queue(), None

    def __enter__(self):
        self.cm = self.tc.websocket_connect("/api/events/ws")
        self.ws = self.cm.__enter__()
        self.ws.send_text(json.dumps({"type": "auth", "token": self.token}))
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        assert self.recv() == "ready"
        return self

    def _read(self):
        try:
            while True:
                self.got.put(json.loads(self.ws.receive_text())["type"])
        except WebSocketDisconnect as e:
            self.code = e.code

    def recv(self):
        return self.got.get(timeout=5)

    def quiet(self):
        """Nothing is said for half a second."""
        time.sleep(0.5)
        return self.got.empty()

    def __exit__(self, *exc):
        if self.code is None:
            # Something for the reader to wake up from; anything but a ping makes the server hang up.
            self.ws.send_text("bye")
        self.reader.join(5)
        self.cm.__exit__(None, None, None)


@pytest.fixture(autouse=True)
def _fresh_ports(monkeypatch):
    monkeypatch.setattr(live_wake, "_ports", ([], 0.0))


def test_hears_own_and_shared_changes_only(app, client, user_h, admin_h, ws_app):  # noqa: F811
    nid = _note(client, user_h, "hello")
    with TestClient(ws_app) as tc, Ears(tc, user_h["Authorization"][7:]) as alice, \
            Ears(tc, admin_h["Authorization"][7:]) as admin:
        client.patch(f"/api/notes/{nid}", headers=user_h, json={"content": "changed"})
        assert alice.recv() == "changed"
        assert admin.quiet()
        # Shared with the admin: they hear of that, and of what changes from then on.
        client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "admin", "permission": "view"})
        assert admin.recv() == "changed"
        client.patch(f"/api/notes/{nid}", headers=user_h, json={"content": "again"})
        assert admin.recv() == "changed" and alice.recv() == "changed"
        assert alice.quiet() and admin.quiet()


def test_hears_live_typing(app, client, user_h, ws_app):  # noqa: F811
    nid = _note(client, user_h, "hello")
    with TestClient(ws_app) as tc, Ears(tc, user_h["Authorization"][7:]) as ears:
        a = WsEd(tc, user_h, nid)
        a.exchange()
        a.type(5, " world")
        a.exchange()  # saved by the live server itself
        assert ears.recv() == "changed"
        a.close()


def test_an_import_names_the_person_not_every_note(app, client, user_h, monkeypatch):
    sent = []
    monkeypatch.setattr(live_wake, "_listeners", lambda *a: [1])
    monkeypatch.setattr(live_wake, "notify", lambda m, app=None: sent.append(m))
    with app.app_context():
        from app.extensions import db
        from app.models import Note
        uid = User.query.filter_by(username="alice").one().id
        db.session.add_all([Note(user_id=uid, title=str(i)) for i in range(30)])
        db.session.commit()
    assert sent == [f"user:{uid}"]


@pytest.mark.parametrize("first, code", [('{"type":"auth","token":"bad"}', 4401), ('{"type":"hi"}', 4400), ("[]", 4400)])
def test_refuses_strangers(ws_app, first, code):  # noqa: F811
    with TestClient(ws_app) as tc, tc.websocket_connect("/api/events/ws") as ws:
        ws.send_text(first)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
        assert e.value.code == code


def test_signed_out_people_are_dropped(app, client, user_h, ws_app, monkeypatch):  # noqa: F811
    monkeypatch.setattr("live_server.events.CHECK_EVERY", 0.2)
    with TestClient(ws_app) as tc, Ears(tc, user_h["Authorization"][7:]) as ears:
        with app.app_context():
            from app.extensions import db
            User.query.filter_by(username="alice").one().token_version = 5
            db.session.commit()
        ears.reader.join(5)
        assert ears.code == 4401
