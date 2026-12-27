import os
import time
import uuid

import pytest
from sqlalchemy import event

from app import worker
from app.extensions import db

from .conftest import login


def test_login_rate_limit_per_username(app, client, user_h):
    app.config.update(LOGIN_MAX_PER_USERNAME=3)
    ip = {"CF-Connecting-IP": "203.0.113.5"}
    for _ in range(3):
        assert client.post("/api/auth/login", headers=ip, json={"username": "alice", "password": "x"}).status_code == 401
    r = client.post("/api/auth/login", headers=ip, json={"username": "alice", "password": "secret1"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    # failures from one address don't lock the same username out from another
    other = {"CF-Connecting-IP": "198.51.100.7"}
    assert client.post("/api/auth/login", headers=other, json={"username": "alice", "password": "secret1"}).status_code == 200
    # other accounts are unaffected
    assert client.post("/api/auth/login", headers=ip, json={"username": "admin", "password": "adminpass"}).status_code == 200


def test_login_spread_out_guessing(app, client, user_h):
    app.config.update(LOGIN_MAX_PER_USERNAME=8, LOGIN_MAX_PER_USERNAME_ALL=5)
    for i in range(5):
        h = {"CF-Connecting-IP": f"203.0.113.{20 + i}"}
        assert client.post("/api/auth/login", headers=h, json={"username": "alice", "password": "x"}).status_code == 401
    # an address that already guessed wrong is now blocked for this username...
    h = {"CF-Connecting-IP": "203.0.113.20"}
    assert client.post("/api/auth/login", headers=h, json={"username": "alice", "password": "secret1"}).status_code == 429
    # ...but the owner on a clean address still gets in
    assert client.post("/api/auth/login", headers={"CF-Connecting-IP": "192.0.2.44"},
                       json={"username": "alice", "password": "secret1"}).status_code == 200


def test_login_success_clears_failures(app, client, user_h):
    app.config.update(LOGIN_MAX_PER_USERNAME=3)
    for _ in range(2):
        client.post("/api/auth/login", json={"username": "alice", "password": "x"})
    assert client.post("/api/auth/login", json={"username": "alice", "password": "secret1"}).status_code == 200
    for _ in range(2):
        client.post("/api/auth/login", json={"username": "alice", "password": "x"})
    assert client.post("/api/auth/login", json={"username": "alice", "password": "secret1"}).status_code == 200


def test_login_rate_limit_per_ip(app, client):
    app.config.update(LOGIN_MAX_PER_IP=4)
    ip = {"CF-Connecting-IP": "203.0.113.9"}
    for i in range(4):
        client.post("/api/auth/login", headers=ip, json={"username": f"user{i}", "password": "x"})
    assert client.post("/api/auth/login", headers=ip, json={"username": "admin", "password": "adminpass"}).status_code == 429
    assert client.post("/api/auth/login", json={"username": "admin", "password": "adminpass"}).status_code == 200


def test_register_rate_limit(app, client):
    app.config.update(REGISTER_MAX_PER_IP=2)
    ip = {"CF-Connecting-IP": "203.0.113.10"}
    for i in range(2):
        assert client.post("/api/auth/register", headers=ip, json={"username": f"new{i}", "password": "secret1"}).status_code == 201
    assert client.post("/api/auth/register", headers=ip, json={"username": "new9", "password": "secret1"}).status_code == 429


def test_password_change_signs_out_other_devices(client, user_h):
    other = login(client, "alice", "secret1")
    r = client.put("/api/auth/me", headers=user_h, json={"current_password": "secret1", "new_password": "newpass1"})
    new_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    assert client.get("/api/auth/me", headers=other).status_code == 401
    assert client.get("/api/auth/me", headers=user_h).status_code == 401
    assert client.get("/api/auth/me", headers=new_h).status_code == 200
    r = client.post("/api/auth/logout-all", headers=new_h).get_json()
    assert client.get("/api/auth/me", headers=new_h).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {r['token']}"}).status_code == 200


def test_admin_password_reset_signs_user_out(client, admin_h, user_h):
    uid = client.get("/api/auth/me", headers=user_h).get_json()["id"]
    client.patch(f"/api/admin/users/{uid}", headers=admin_h, json={"password": "reset123"})
    assert client.get("/api/auth/me", headers=user_h).status_code == 401


def test_health_reports_workers(app, client, tmp_path):
    app.config.update(WORKER_CHECK_ENABLED=True, WORKER_HEARTBEAT_DIR=str(tmp_path), WORKER_STALE_SECONDS=60)
    worker.STARTED_AT = time.time() - 3600
    r = client.get("/api/health")
    assert r.status_code == 503 and r.get_json()["workers"]["main"]["ok"] is False
    with app.app_context():
        worker.beat("main")
        worker.beat("slow")
        worker.beat("mcp")  # the MCP server process beats too
        worker.beat("live")  # and the live-editing WebSocket server
    r = client.get("/api/health")
    assert r.status_code == 200 and r.get_json()["workers"]["slow"]["ok"]
    old = time.time() - 120
    os.utime(tmp_path / "notes-worker-slow.hb", (old, old))
    assert client.get("/api/health").status_code == 503


def test_note_list_query_count(app, client, user_h):
    for i in range(40):
        client.put(f"/api/notes/{uuid.uuid4()}", headers=user_h, json={"title": f"t{i}"})
    n = [0]
    with app.app_context():
        listener = lambda *a: n.__setitem__(0, n[0] + 1)  # noqa: E731
        event.listen(db.engine, "before_cursor_execute", listener)
        try:
            r = client.get("/api/notes", headers=user_h)
        finally:
            event.remove(db.engine, "before_cursor_execute", listener)
    assert len(r.get_json()["notes"]) == 40
    assert n[0] <= 8, n[0]


def test_retry_after_exposed(client):
    r = client.get("/api/health", headers={"Origin": "https://notes.cat2.link"})
    assert "Retry-After" in r.headers.get("Access-Control-Expose-Headers", "")


def test_api_responses_are_not_cached(client):
    res = client.get("/api/config")
    assert res.headers["Cache-Control"] == "no-store"
    assert "Authorization" in res.headers.get("Vary", "")


@pytest.mark.parametrize("path, body", [
    ("/api/push/subscribe", {"endpoint": "https://push.example.com/1", "keys": "p256dh auth"}),
    ("/api/push/subscribe", {"endpoint": "https://push.example.com/1", "keys": {"p256dh": 1, "auth": ["a"]}}),
    ("/api/push/unsubscribe", {"endpoint": ["https://push.example.com/1"]}),
    ("/api/push/unsubscribe", {"subscription": 1}),
    ("/api/oauth/consent", {"request": 1}),
    ("/oauth/token", {"grant_type": "refresh_token", "refresh_token": 1}),
])
def test_values_of_the_wrong_kind_are_refused(client, user_h, path, body):
    assert client.post(path, headers=user_h, json=body).status_code == 400


def test_revoking_what_is_no_token_does_nothing(client):
    for token in (1, ["a"], "not-a-token"):
        assert client.post("/oauth/revoke", json={"token": token}).status_code == 200


def test_two_processes_may_beat_at_once(app, tmp_path, monkeypatch):
    """There are several live servers and one heartbeat for all: nothing goes wrong when another one is in the middle of it."""
    app.config["WORKER_HEARTBEAT_DIR"] = str(tmp_path)
    replace, others = os.replace, [1234567]

    def meanwhile(*a):
        if others:
            monkeypatch.setattr(os, "getpid", others.pop)
            worker.beat("live")
        replace(*a)
    monkeypatch.setattr(os, "replace", meanwhile)
    with app.app_context():
        worker.beat("live")
        assert worker.worker_status()["live"]["ok"]
    assert [p.name for p in tmp_path.glob("*.hb*")] == ["notes-worker-live.hb"]
