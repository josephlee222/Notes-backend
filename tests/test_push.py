"""Reminders as push messages (app/push.py), sent to a push service on this machine that reads them like a browser."""
import base64
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import push
from app.extensions import db
from app.models import Note, PushSubscription, User, utcnow
from app.push import first_words, send_due_reminders
from app.utils import parse_dt

from .conftest import login

AUTH = b"0123456789abcdef"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def public(key):
    return b64(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


@pytest.fixture
def service():
    """A push service. The end of a device's address says how it behaves: /ok, /busy (503), /gone (410), /denied
    (403), /slow (answers after a second), /drip (a byte now and then, without end) or /silent (never answers)."""
    device = ec.generate_private_key(ec.SECP256R1())
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            how = self.path.rsplit("/", 1)[-1]
            srv.got.append({"to": self.path, "headers": self.headers,
                            **json.loads(http_ece.decrypt(body, private_key=device, auth_secret=AUTH))})
            if how == "silent":
                stop.wait(20)
                return
            if how == "drip":
                self.wfile.write(b"HTTP/1.1 201 Created\r\n")
                while not stop.wait(0.1):
                    self.wfile.write(b"X")
                return
            if how == "slow":
                time.sleep(1)
            self.send_response(srv.answers.get(self.path) or {"busy": 503, "gone": 410, "denied": 403}.get(how, 201))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.got, srv.answers, srv.key = [], {}, public(device)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield srv
    stop.set()
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def keys(app, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    app.config.update(VAPID_PUBLIC_KEY=public(key),
                      VAPID_PRIVATE_KEY=b64(key.private_numbers().private_value.to_bytes(32, "big")))
    monkeypatch.setattr(push, "TIMEOUT", 1.5)
    push._waiting.clear()
    yield
    push._waiting.clear()


@pytest.fixture
def device(client, service):
    """device(headers, "phone/ok") registers a device; returns its address."""
    def add(headers, path):
        endpoint = f"http://127.0.0.1:{service.server_port}/{path}"
        r = client.post("/api/push/subscribe", headers=headers, json={"subscription": {
            "endpoint": endpoint, "keys": {"p256dh": service.key, "auth": b64(AUTH)}}})
        assert r.status_code == 201
        return endpoint
    return add


def ago(**kw):
    return (utcnow() - timedelta(**kw)).isoformat() + "Z"


def add_note(client, headers, **fields):
    r = client.post("/api/notes", headers=headers, json={"title": "Pill", "content": "take it", **fields})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def person(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


def ring(app, later=timedelta(), **kw):
    with app.app_context():
        return send_due_reminders(utcnow() + later, **kw)


def stamp(note):
    """Its reminder's time as JavaScript's Date.parse has it."""
    return int(parse_dt(note["reminder_at"]).replace(tzinfo=timezone.utc).timestamp() * 1000)


def to(service):
    return [m["to"] for m in service.got]


# ---- how it is sent ----------------------------------------------------------

def test_message_waits_two_days_and_wakes_the_phone(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, reminder_at=ago(minutes=1))
    assert ring(app) == 1
    [m] = service.got
    assert m["headers"]["ttl"] == "172800" and m["headers"]["Urgency"] == "high"
    assert m["headers"]["Topic"] == n["id"].replace("-", "") and len(m["headers"]["Topic"]) == 32
    assert (m["title"], m["body"], m["url"]) == ("Pill", "take it", f"/note/{n['id']}?rang={stamp(n)}") and m["repeats"] is False
    assert m["at"] == n["reminder_at"]
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["reminder_sent"] is True


def test_silent_device_does_not_stop_the_others(app, client, user_h, service, device):
    bob = person(client, "bob")
    device(user_h, "old/silent")
    device(bob, "phone/ok")
    for title in ("one", "two", "three"):
        add_note(client, user_h, title=title, reminder_at=ago(minutes=2))
    add_note(client, bob, title="Bob's", reminder_at=ago(minutes=1))
    beats = []
    started = time.monotonic()
    assert ring(app, beat=lambda: beats.append(time.monotonic())) == 4
    # Alice's three reminders wait for her silent device only once.
    assert time.monotonic() - started < 3
    assert to(service) == ["/old/silent", "/phone/ok"]
    assert len(beats) == 4
    time.sleep(0.3)
    assert "push" not in [t.name for t in threading.enumerate()]  # the silent request has ended too


def test_push_service_that_answers_one_byte_at_a_time_does_not_stop_the_others(app, client, user_h, service, device):
    bob = person(client, "bob")
    device(user_h, "old/drip")
    device(bob, "phone/ok")
    add_note(client, user_h, reminder_at=ago(minutes=2))
    add_note(client, bob, title="Bob's", reminder_at=ago(minutes=1))
    round_ = threading.Thread(target=ring, args=(app,), daemon=True)
    round_.start()
    round_.join(5)
    assert to(service) == ["/old/drip", "/phone/ok"] and len(push._waiting) == 1


def test_worker_beats_while_it_sends(app, client, user_h, device, tmp_path):
    from app import worker

    app.config["WORKER_HEARTBEAT_DIR"] = str(tmp_path)
    device(user_h, "phone/ok")
    add_note(client, user_h, reminder_at=ago(minutes=1))
    with app.app_context():
        worker._main_iteration({"last_hourly": time.time()})
        assert worker.worker_status()["main"]["age"] == 0


def test_nothing_is_locked_while_a_push_service_is_slow(app, client, user_h, service, device, tmp_path):
    device(user_h, "phone/slow")
    push.TIMEOUT = 6
    for title in ("one", "two"):
        add_note(client, user_h, title=title, reminder_at=ago(minutes=1))
    t = threading.Thread(target=ring, args=(app,))
    t.start()
    other = sqlite3.connect(tmp_path / "test.db", timeout=0.3, isolation_level=None)
    writes = 0
    while t.is_alive():
        other.execute("BEGIN IMMEDIATE")  # "database is locked" when the worker holds the lock
        other.execute("COMMIT")
        writes += 1
        time.sleep(0.05)
    t.join()
    assert len(service.got) == 2 and writes > 10


# ---- never twice, and not lost -----------------------------------------------

def test_two_workers_send_each_reminder_once(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    for i in range(12):
        add_note(client, user_h, title=f"n{i}", reminder_at=ago(minutes=1))
    counts = []
    workers = [threading.Thread(target=lambda: counts.append(ring(app))) for _ in range(3)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert sum(counts) == 12
    assert sorted(m["title"] for m in service.got) == sorted(f"n{i}" for i in range(12))


def test_restart_in_the_middle_does_not_repeat(app, client, user_h, service, device, monkeypatch):
    device(user_h, "phone/ok")
    for title in ("one", "two", "three"):
        add_note(client, user_h, title=title, reminder_at=ago(minutes=1))
    real, calls = push._post, []

    def dies_on_the_second(*a):
        calls.append(a)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*a)

    monkeypatch.setattr(push, "_post", dies_on_the_second)
    with pytest.raises(KeyboardInterrupt):
        ring(app)
    monkeypatch.setattr(push, "_post", real)
    assert ring(app) == 1
    titles = [m["title"] for m in service.got]
    assert len(titles) == len(set(titles)) == 2


def test_only_the_devices_that_failed_are_tried_again(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    device(user_h, "laptop/busy")
    device(user_h, "tablet/denied")
    n = add_note(client, user_h, reminder_at=ago(minutes=1))
    ring(app)
    assert sorted(to(service)) == ["/laptop/busy", "/phone/ok", "/tablet/denied"]
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["reminder_sent"] is True
    service.got.clear()
    ring(app)
    assert to(service) == []  # not at once
    ring(app, timedelta(minutes=2))
    assert to(service) == ["/laptop/busy"]
    service.answers["/laptop/busy"] = 201  # the push service is back
    ring(app, timedelta(minutes=5))
    ring(app, timedelta(minutes=60))
    assert to(service) == ["/laptop/busy"] * 2


def test_gives_up_after_about_two_hours(app, client, user_h, service, device):
    device(user_h, "phone/busy")
    add_note(client, user_h, reminder_at=ago(seconds=1))
    tries = []
    for minute in range(0, 300):
        before = len(service.got)
        ring(app, timedelta(minutes=minute))
        if len(service.got) > before:
            tries.append(minute)
    gaps = [b - a for a, b in zip(tries, tries[1:])]
    assert gaps == sorted(gaps) and 110 <= tries[-1] <= 135
    assert not push._waiting


@pytest.mark.parametrize("change", ["moved", "cleared", "trash", "disabled", "off", "unsubscribed"])
def test_retry_follows_what_changed_since(app, client, admin_h, user_h, service, device, change):
    endpoint = device(user_h, "phone/busy")
    n = add_note(client, user_h, reminder_at=ago(minutes=1))
    ring(app)
    service.got.clear()
    note, me = f"/api/notes/{n['id']}", client.get("/api/auth/me", headers=user_h).get_json()
    if change == "moved":
        client.patch(note + "/mine", headers=user_h, json={"reminder_at": "2090-01-01T00:00:00Z"})
    elif change == "cleared":
        client.patch(note + "/mine", headers=user_h, json={"reminder_at": None})
    elif change == "trash":
        client.delete(note, headers=user_h)
    elif change == "disabled":
        client.patch(f"/api/admin/users/{me['id']}", headers=admin_h, json={"is_active": False})
    elif change == "off":
        client.put("/api/modules/reminders", headers=user_h, json={"enabled": False})
    else:
        client.post("/api/push/unsubscribe", headers=user_h, json={"endpoint": endpoint})
    ring(app, timedelta(minutes=5))
    assert service.got == [] and not push._waiting


def test_device_that_left_is_forgotten(app, client, user_h, service, device):
    device(user_h, "phone/gone")
    kept = device(user_h, "laptop/ok")
    add_note(client, user_h, reminder_at=ago(minutes=1))
    ring(app)
    with app.app_context():
        assert [s.endpoint for s in PushSubscription.query] == [kept]


def test_a_device_that_joins_meanwhile_is_kept(app, client, user_h, service, device, monkeypatch):
    old, real = device(user_h, "phone/gone"), push._post

    def replaced_while_sending(*message):
        client.post("/api/push/unsubscribe", headers=user_h, json={"endpoint": old})
        device(user_h, "phone/ok")  # SQLite gives it the id that has just become free
        return real(*message)

    monkeypatch.setattr(push, "_post", replaced_while_sending)
    add_note(client, user_h, reminder_at=ago(minutes=1))
    ring(app)
    with app.app_context():
        assert [s.endpoint.rsplit("/", 1)[-1] for s in PushSubscription.query] == ["ok"]


def test_an_odd_old_reminder_does_not_stop_the_text(app, client, user_h):
    n = add_note(client, user_h, title="t", content="c")
    with app.app_context():
        db.session.get(Note, n["id"]).reminder_at = datetime(26, 1, 1)
        db.session.commit()
    n = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    r = client.put(f"/api/notes/{n['id']}", headers=user_h, json={**n, "content": "c edited", "base_title": "t", "base_content": "c"})
    assert r.status_code == 200 and r.get_json()["content"] == "c edited"
    assert client.put(f"/api/notes/{n['id']}", headers=user_h, json={"reminder_at": "0027-01-01T00:00:00Z"}).status_code == 400


# ---- who gets it -------------------------------------------------------------

def test_signing_out_other_devices_drops_their_subscriptions(app, client, admin_h, user_h, service, device):
    here = device(user_h, "laptop/ok")
    device(user_h, "phone/ok")
    device(admin_h, "admin/ok")

    def left():
        with app.app_context():
            uid = User.query.filter_by(username="alice").one().id
            return [s.endpoint for s in PushSubscription.query.filter_by(user_id=uid)]

    r = client.post("/api/auth/logout-all", headers=user_h, json={"push_endpoint": here})
    user_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    assert left() == [here]

    device(user_h, "phone/ok")
    wrong = {"current_password": "nope", "new_password": "secret2", "push_endpoint": here}
    assert client.put("/api/auth/me", headers=user_h, json=wrong).status_code == 403
    assert len(left()) == 2
    r = client.put("/api/auth/me", headers=user_h, json={**wrong, "current_password": "secret1"})
    user_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    assert left() == [here]

    # An earlier version of the web app doesn't say which one it is, so none of them is dropped.
    r = client.post("/api/auth/logout-all", headers=user_h, json={"keep_current": True})
    user_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    assert left() == [here]

    # Nothing to keep: this device has none, or is signed out as well.
    r = client.post("/api/auth/logout-all", headers=user_h, json={"push_endpoint": None})
    user_h = {"Authorization": f"Bearer {r.get_json()['token']}"}
    assert left() == []
    device(user_h, "laptop/ok")
    client.post("/api/auth/logout-all", headers=user_h, json={"keep_current": False, "push_endpoint": here})
    assert left() == []
    user_h = login(client, "alice", "secret2")
    device(user_h, "phone/ok")
    client.put("/api/auth/me", headers=user_h, json={"current_password": "secret2", "new_password": "secret3",
                                                     "push_endpoint": {"not": "text"}})
    assert left() == []

    device(login(client, "alice", "secret3"), "phone/ok")
    with app.app_context():
        uid = User.query.filter_by(username="alice").one().id
    client.patch(f"/api/admin/users/{uid}", headers=admin_h, json={"password": "secret4"})
    assert left() == []
    with app.app_context():
        assert PushSubscription.query.count() == 1  # the admin's own


def test_disabled_account_gets_nothing(app, client, admin_h, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, reminder_at=ago(minutes=1))
    client.patch(f"/api/admin/users/{n['owner_id']}", headers=admin_h, json={"is_active": False})
    assert ring(app) == 1  # marked as sent, so it doesn't ring when the account comes back
    assert service.got == []
    with app.app_context():
        assert db.session.get(Note, n["id"]).reminder_sent_at is not None
    client.patch(f"/api/admin/users/{n['owner_id']}", headers=admin_h, json={"is_active": True})
    client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json={"reminder_at": ago(seconds=1)})
    ring(app)
    assert to(service) == ["/phone/ok"]  # its devices are still known


def test_person_who_lost_access_gets_nothing(app, client, user_h, service, device):
    bob = person(client, "bob")
    device(bob, "bob/ok")
    n = add_note(client, user_h)
    people = f"/api/notes/{n['id']}/collaborators"
    who = client.post(people, headers=user_h, json={"username": "bob", "permission": "view"}).get_json()
    mine = f"/api/notes/{n['id']}/mine"
    client.patch(mine, headers=bob, json={"reminder_at": ago(minutes=1)})
    ring(app)
    assert to(service) == ["/bob/ok"]
    client.patch(mine, headers=bob, json={"reminder_at": ago(seconds=30)})
    bob_id = who.get("user_id") or who["collaborators"][0]["user_id"]
    assert client.delete(f"{people}/{bob_id}", headers=user_h).status_code == 200
    ring(app)
    assert to(service) == ["/bob/ok"]


# ---- old reminders -----------------------------------------------------------

def test_imported_old_reminders_do_not_ring(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    now = utcnow().isoformat() + "Z"
    old = [add_note(client, user_h, title=t, reminder_at=at, updated_at=now)
           for t, at in (("2023", "2023-05-01T08:00:00Z"), ("an hour ago", ago(hours=1)))]
    late = add_note(client, user_h, title="made offline", reminder_at=ago(hours=1), updated_at=ago(hours=2))
    assert [n["reminder_sent"] for n in old] == [True, True] and late["reminder_sent"] is False
    assert old[0]["reminder_at"] == "2023-05-01T08:00:00Z"  # the note keeps it
    ring(app)
    assert [m["title"] for m in service.got] == ["made offline"]


def test_restored_note_does_not_ring_for_last_week(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, title="old", updated_at=ago(days=10), reminder_at=ago(days=9), deleted=True)
    ring(app)
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"deleted": False})
    assert ring(app) == 1 and service.got == []


def test_putting_a_passed_reminder_back_does_not_ring_again(app, client, user_h, service, device):
    """"Done" on a reminder in the web app, then Undo."""
    device(user_h, "phone/ok")
    n = add_note(client, user_h, reminder_at=ago(hours=1), updated_at=ago(hours=2))
    ring(app)
    for at in (None, n["reminder_at"]):
        r = client.post("/api/notes/settings", headers=user_h, json={"items": [{"id": n["id"], "reminder_at": at}]})
        assert r.get_json()["notes"][0]["reminder_at"] == at
    assert r.get_json()["notes"][0]["reminder_sent"] is True
    ring(app)
    assert to(service) == ["/phone/ok"]
    # One that was set before its time and arrives after it (the phone was offline) still rings.
    client.post("/api/notes/settings", headers=user_h, json={"items": [
        {"id": n["id"], "reminder_at": ago(minutes=30), "settings_at": ago(minutes=50)}]})
    ring(app)
    assert to(service) == ["/phone/ok"] * 2


def test_archived_note_rings(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    add_note(client, user_h, archived=True, reminder_at=ago(minutes=1))
    ring(app)
    assert to(service) == ["/phone/ok"]


# ---- reminders that repeat ---------------------------------------------------

def daily(minutes_ago=1, every=1):
    """The fields of one that rang (or should have) that long ago for the first time."""
    first = (utcnow() - timedelta(minutes=minutes_ago)).replace(second=0, microsecond=0)
    return {"reminder_at": first.isoformat() + "Z", "updated_at": ago(days=9),
            "reminder_repeat": f"FREQ=DAILY{f';INTERVAL={every}' * (every > 1)};DTSTART={first:%Y%m%dT%H%M}00;TZID=UTC"}


def next_of(note, days=1):
    return (parse_dt(note["reminder_at"]) + timedelta(days=days)).isoformat() + "Z"


def shared_with_bob(client, user_h, **fields):
    """A note of Alice's that Bob may view."""
    bob, n = person(client, "bob"), add_note(client, user_h, **fields)
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    return bob, n


def test_a_repeating_reminder_rings_and_goes_on(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, **daily())
    before = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    assert ring(app) == 1 and ring(app) == 0
    [m] = service.got
    assert (m["at"], m["url"]) == (n["reminder_at"], f"/note/{n['id']}?rang={stamp(n)}") and m["repeats"] is True
    [now] = client.get(f"/api/notes?since={before}", headers=user_h).get_json()["notes"]  # her other devices hear of it
    assert (now["reminder_at"], now["reminder_repeat"], now["reminder_sent"]) == (next_of(n), n["reminder_repeat"], False)
    assert now["updated_at"] == n["updated_at"]
    assert ring(app, timedelta(days=1)) == 1 and len(service.got) == 2 and service.got[1]["at"] == next_of(n)


def test_a_repeating_reminder_of_someone_it_is_shared_with(app, client, user_h, service, device):
    bob, n = shared_with_bob(client, user_h)
    device(user_h, "phone/ok")
    device(bob, "bob/ok")
    first = daily()
    client.patch(f"/api/notes/{n['id']}/mine", headers=bob, json=first)
    before = client.get("/api/notes", headers=bob).get_json()["server_time"]
    assert ring(app) == 1 and to(service) == ["/bob/ok"]
    [now] = client.get(f"/api/notes?since={before}", headers=bob).get_json()["notes"]
    assert (now["reminder_at"], now["reminder_repeat"]) == (next_of(first), first["reminder_repeat"])
    assert client.get(f"/api/notes?since={before}", headers=user_h).get_json()["notes"] == []


def test_a_repeating_reminder_is_sent_once_by_several_workers(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    for i in range(6):
        add_note(client, user_h, title=f"n{i}", **daily())
    workers = [threading.Thread(target=ring, args=(app,)) for _ in range(3)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert sorted(m["title"] for m in service.got) == sorted(f"n{i}" for i in range(6))


@pytest.mark.parametrize("change, rings", [
    ({}, True), ({"pinned": True}, True), ({"reminder_at": "snooze"}, False), ({"reminder_at": None}, False),
    ({"reminder_repeat": None}, False)])
def test_a_retry_after_a_repeating_reminder_went_on(app, client, user_h, service, device, change, rings):
    device(user_h, "phone/busy")
    n = add_note(client, user_h, **daily())
    ring(app)
    service.got.clear()
    if change.get("reminder_at"):
        change = {"reminder_at": ago(minutes=-60)}
    if change:
        client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json=change)
    ring(app, timedelta(minutes=5))
    assert [m["at"] for m in service.got] == [n["reminder_at"]] * rings


def test_a_repeating_reminder_that_is_days_late_goes_on_without_a_sound(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, **daily(minutes_ago=2 * 24 * 60 + 5, every=3))
    ring(app)
    now = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert service.got == [] and (now["reminder_at"], now["reminder_sent"]) == (next_of(n, days=3), False)


def test_after_days_without_the_server_a_repeating_reminder_rings_for_the_last_time(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, **daily(minutes_ago=2 * 24 * 60 + 5))
    ring(app)
    assert [m["at"] for m in service.got] == [next_of(n, days=2)]
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["reminder_at"] == next_of(n, days=3)


def test_a_repeating_reminder_does_not_ring_for_times_that_passed_in_trash(app, client, user_h, service, device):
    first = daily()
    bob, n = shared_with_bob(client, user_h, **first)
    client.patch(f"/api/notes/{n['id']}/mine", headers=bob, json=first)
    once = add_note(client, user_h, title="Once", reminder_at=first["reminder_at"], updated_at=ago(days=9))
    device(user_h, "phone/ok")
    device(bob, "bob/ok")
    for note in (n, once):
        client.delete(f"/api/notes/{note['id']}", headers=user_h)
    ring(app)
    assert service.got == []
    for note in (n, once):
        client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"deleted": False})
    ring(app, timedelta(hours=1))
    assert [m["title"] for m in service.got] == ["Once"]
    for h in (user_h, bob):
        assert client.get(f"/api/notes/{n['id']}", headers=h).get_json()["reminder_at"] == next_of(n)
    ring(app, timedelta(days=1))
    assert sorted(to(service)[1:]) == ["/bob/ok", "/phone/ok"]


def test_a_rule_that_changes_while_it_falls_due(app, client, user_h, service, device, monkeypatch):
    """The worker has read the reminder, and before it marks it as sent the person makes it repeat."""
    device(user_h, "phone/ok")
    fields = daily()
    n = add_note(client, user_h, reminder_at=fields["reminder_at"], updated_at=ago(days=9))
    real = push._claim

    def slow(*a):
        monkeypatch.setattr(push, "_claim", real)
        client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json={"reminder_repeat": fields["reminder_repeat"]})
        return real(*a)

    monkeypatch.setattr(push, "_claim", slow)
    assert (ring(app), ring(app), ring(app)) == (0, 1, 0) and len(service.got) == 1
    now = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert (now["reminder_at"], now["reminder_sent"]) == (next_of(n), False)


def test_a_rule_nobody_can_read_any_more_rings_once(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, **daily())
    with app.app_context():
        db.session.get(Note, n["id"]).reminder_repeat = "FREQ=DAILY;DTSTART=20260101T090000;TZID=Mars/Base"
        db.session.commit()
    assert ring(app) == 1 and ring(app) == 0 and len(service.got) == 1
    r = client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json={"reminder_at": ago(minutes=-5)})
    assert r.status_code == 200 and r.get_json()["reminder_sent"] is False
    assert ring(app, timedelta(minutes=6)) == 1


# ---- what it says ------------------------------------------------------------

@pytest.mark.parametrize("letter", ["日", "😀", "\""])
def test_the_longest_message_fits(app, client, user_h, service, device, letter):
    """Push services refuse one of more than 4 KB."""
    device(user_h, "phone/ok")
    add_note(client, user_h, title=letter * 255, content=letter * 500, reminder_at=ago(minutes=1))
    ring(app)
    [m] = service.got
    assert m["title"] == letter * 255 and int(m["headers"]["Content-Length"]) < 2300


@pytest.mark.parametrize("content, text", [
    ("![photo](https://h/uploads/0f.png)\nBuy milk", "Buy milk"),
    ("- [ ] **Call** the [bank](https://x)", "Call the bank"),
    ("# Pill\n\n## Take _two_ with water", "Take two with water"),
    ("> * see [[Plan B|the plan]] and [[Plan C]]", "see the plan and Plan C"),
    ("well-known snake_case at 2026-12-24, 5*3", "well-known snake_case at 2026-12-24, 5*3"),
    ("---\n| a | b |\n|---|---|\n```js\nlet x\n```\nafter", "after"),
    (r"2 \* 3 \_ 4<br>", "2 * 3 _ 4"),
    ("1. ~~Old~~ `new` ***both***", "1. Old new both"),
    ("![only](a.png)", ""),
    ("", ""),
    ("x" * 200, "x" * 140 + "…"),
    ("![](data:image/png;base64," + "A" * 5000 + ")\nBuy milk", "Buy milk"),
])
def test_first_words(content, text):
    assert first_words(content, "Pill") == text


def test_first_words_is_quick_on_a_hostile_note():
    started = time.monotonic()
    first_words("[" * 500_000 + "\n" + "*a" * 500_000)
    first_words(("<x " + "![" * 990 + ">\n") * 1000)
    assert time.monotonic() - started < 1


def test_locked_note_keeps_its_secret(app, client, user_h, service, device):
    device(user_h, "phone/ok")
    n = add_note(client, user_h, title="", content="", reminder_at=ago(minutes=1), locked=True, encrypted="{}")
    with app.app_context():  # as a note could be that was locked by an older app
        db.session.get(Note, n["id"]).content = "secret words"
        db.session.commit()
    ring(app)
    [m] = service.got
    assert (m["title"], m["body"]) == ("Locked note", "Reminder")


def test_undo_right_after_done_does_not_ring_again(app, client, user_h, service, device):
    """Also in the first minutes, and for someone's own reminder on a note that is shared with them."""
    device(user_h, "phone/ok")
    bob = person(client, "bob")
    device(bob, "bob/ok")
    n = add_note(client, user_h)
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    just_now = ago(seconds=20)

    def put(who, at):
        items = [{"id": n["id"], "reminder_at": at}]
        r = client.post("/api/notes/settings", headers=who, json={"items": items})
        assert r.get_json()["notes"][0]["reminder_at"] == at

    for who in (user_h, bob):
        put(who, just_now)
    assert ring(app) == 2
    for who in (user_h, bob):
        put(who, None)
        put(who, just_now)
    assert ring(app) == 0 and sorted(to(service)) == ["/bob/ok", "/phone/ok"]
    # Later the same day it rings again.
    put(user_h, ago(minutes=-10))
    assert ring(app, timedelta(minutes=11)) == 1
