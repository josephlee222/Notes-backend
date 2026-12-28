"""Snooze and Done on a reminder's notification (app/reminder_actions.py), with the token its push message carried."""
import pytest

from app import reminder_actions
from app.extensions import db
from app.models import Note, User, utcnow
from app.push import _claim, reminder_payload
from app.utils import parse_dt

from .test_push import ago, daily, next_of, shared_with_bob, stamp


@pytest.fixture
def rung(app, client, user_h):
    """rung(**fields) -> (a note whose reminder has just rung, the token on its notification)"""
    def ring(who="alice", note=None, **fields):
        n = note or client.post("/api/notes", headers=user_h, json={"title": "Secret plan", "content": "text", **fields}).get_json()
        with app.app_context():
            note, user = db.session.get(Note, n["id"]), User.query.filter_by(username=who).one()
            mine, at = note.settings_for(user), parse_dt(n["reminder_at"])
            token = reminder_payload(note, user, at)["act"]
            assert _claim(type(mine), mine.id, at, mine.reminder_repeat, utcnow())
        return n, token
    return ring


@pytest.fixture
def act(client):
    """What the service worker sends: nobody is signed in."""
    def send(token, action, **more):
        r = client.post("/api/reminders/act", json={"token": token, "action": action, **more})
        return r.status_code, r.get_json()
    return send


def soon(text, minutes):
    return abs((parse_dt(text) - utcnow()).total_seconds() - minutes * 60) < 20


def test_snooze_and_done_on_one_that_rings_once(client, user_h, rung, act):
    n, token = rung(reminder_at=ago(minutes=1))
    status, d = act(token, "snooze")
    assert status == 200 and d.keys() == {"ok", "note_id", "reminder_at", "reminder_repeat"}  # nothing of the note's text
    assert d["note_id"] == n["id"] and soon(d["reminder_at"], 60) and d["reminder_repeat"] is None
    now = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert (now["reminder_at"], now["reminder_sent"]) == (d["reminder_at"], False) and now["updated_at"] > n["updated_at"]
    for action in ("snooze", "done"):  # from another device: too late
        status, d = act(token, action)
        assert (status, d["code"]) == (409, "reminder_moved")

    n, token = rung(reminder_at=ago(minutes=1))
    assert act(token, "done") == (200, {"ok": True, "note_id": n["id"], "reminder_at": None, "reminder_repeat": None})
    assert act(token, "done")[0] == 409


def test_snooze_and_done_on_one_that_repeats(client, user_h, rung, act):
    n, token = rung(**daily())
    then = {"ok": True, "note_id": n["id"], "reminder_at": next_of(n), "reminder_repeat": n["reminder_repeat"]}
    before = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert act(token, "done") == (200, then)
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json() == before  # its next time was set already
    status, d = act(token, "snooze", minutes=10)
    assert status == 200 and soon(d["reminder_at"], 10) and d["reminder_repeat"] == n["reminder_repeat"]
    assert act(token, "snooze")[0] == 409 and act(token, "done")[0] == 409


@pytest.mark.parametrize("change", [{"reminder_at": "2090-01-01T00:00:00Z"}, {"reminder_at": None}, {"reminder_repeat": None}])
def test_one_that_was_changed_since(client, user_h, rung, act, change):
    n, token = rung(**daily())
    client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json=change)
    held = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert act(token, "snooze")[0] == act(token, "done")[0] == 409
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json() == held


def test_a_reminder_on_a_note_that_is_only_shared_to_view(client, user_h, rung, act):
    bob, n = shared_with_bob(client, user_h)
    mine = f"/api/notes/{n['id']}/mine"
    token = rung("bob", client.patch(mine, headers=bob, json={"reminder_at": ago(minutes=1)}).get_json())[1]
    alices = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    before = client.get("/api/notes", headers=bob).get_json()["server_time"]
    status, d = act(token, "snooze", minutes=5)
    [told] = client.get(f"/api/notes?since={before}", headers=bob).get_json()["notes"]  # his other devices
    assert status == 200 and told["reminder_at"] == d["reminder_at"]
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json() == alices
    client.patch(mine, headers=bob, json={"reminder_at": None})
    token = rung("bob", client.patch(mine, headers=bob, json={"reminder_at": ago(minutes=1)}).get_json())[1]
    [who] = client.get(f"/api/notes/{n['id']}/collaborators", headers=user_h).get_json()["collaborators"]
    client.delete(f"/api/notes/{n['id']}/collaborators/{who['user_id']}", headers=user_h)
    assert act(token, "done")[0] == 404


def test_who_and_what_the_token_is_good_for(app, client, admin_h, user_h, rung, act, monkeypatch):
    n, token = rung(reminder_at=ago(minutes=1))
    with app.app_context():
        other = reminder_actions.URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="other").dumps([n["id"], 1, stamp(n), 0])
    for bad in (None, "", 5, ["x"], "x", token[:-2], token.replace(".", "x.", 1), other):
        assert act(bad, "done")[0] == 401, bad
    for body in ({"action": "done"}, {"token": token}, {"token": token, "action": "delete"}, [], "x"):
        assert client.post("/api/reminders/act", json=body).status_code in (400, 401), body
    for minutes in (0, 4, -5, 7 * 24 * 60 + 1, 60.5, "60", True, None):
        assert act(token, "snooze", minutes=minutes)[0] == 400, minutes

    note, me = f"/api/notes/{n['id']}", client.get("/api/auth/me", headers=user_h).get_json()["id"]
    client.put("/api/modules/reminders", headers=user_h, json={"enabled": False})
    status, d = act(token, "done")
    assert (status, d["code"]) == (403, "module_disabled")
    client.put("/api/modules/reminders", headers=user_h, json={"enabled": True})
    client.patch(f"/api/admin/users/{me}", headers=admin_h, json={"is_active": False})
    assert act(token, "done")[0] == 403
    client.patch(f"/api/admin/users/{me}", headers=admin_h, json={"is_active": True})
    client.delete(note, headers=user_h)
    assert act(token, "done")[0] == 404
    client.patch(note, headers=user_h, json={"deleted": False})
    assert client.get(note, headers=user_h).get_json()["reminder_at"] == n["reminder_at"]  # nothing got through

    import itsdangerous.timed
    clock = itsdangerous.timed.time.time
    for days, status in ((4, 401), (2.9, 200)):
        with monkeypatch.context() as m:
            m.setattr(itsdangerous.timed.time, "time", lambda: clock() + days * 86400)
            assert act(token, "snooze")[0] == status
    n, token = rung(reminder_at=ago(minutes=1))
    client.post("/api/auth/logout-all", headers=user_h, json={"keep_current": True})
    assert act(token, "done")[0] == 401


def test_the_web_app_may_call_it_from_its_own_address(app, client):
    r = client.options("/api/reminders/act", headers={
        "Origin": app.config["CORS_ORIGINS"][0], "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"})
    assert r.headers["Access-Control-Allow-Origin"] == app.config["CORS_ORIGINS"][0]
    assert "content-type" in r.headers["Access-Control-Allow-Headers"].lower()


def test_a_flood_of_requests_is_slowed_down(app, client, act):
    app.config["PUBLIC_MAX_PER_MINUTE"] = 3
    from app.social import _hits
    _hits.clear()
    assert [act("x", "done")[0] for _ in range(4)] == [401, 401, 401, 429]
    _hits.clear()


def test_other_devices_hear_of_a_snooze(app, client, user_h, rung, act):
    from app import note_events
    heard = []
    note_events._after.append(heard.extend)
    try:
        n, token = rung(**daily())
        heard.clear()
        act(token, "done")
        assert heard == []
        act(token, "snooze")
        assert [(c.note_id, c.kind) for c in heard] == [(n["id"], "updated")]
    finally:
        note_events._after.remove(heard.extend)


def test_whether_a_reminder_is_still_the_one_that_rang():
    class Mine:
        def __init__(self, at, rule):
            self.reminder_at, self.reminder_repeat = parse_dt(at), rule

    rule, at = "FREQ=DAILY;DTSTART=20260101T090000;TZID=UTC", 1767258000000  # 2026-01-01T09:00Z
    for when, repeats, is_it in (
        ("2026-01-01T09:00:00Z", None, True), ("2026-01-01T09:00:00.000400Z", None, True), ("2026-01-02T09:00:00Z", None, False),
        ("2026-01-01T09:00:00Z", rule, True), ("2026-01-02T09:00:00Z", rule, True), ("2026-01-05T09:00:00Z", rule, True),
        ("2026-01-02T10:00:00Z", rule, False), ("2025-12-31T09:00:00Z", rule, False), (None, None, False),
        ("2026-01-02T09:00:00Z", "FREQ=DAILY;DTSTART=20260101T090000;TZID=Mars/Base", False),
    ):
        assert reminder_actions.is_occurrence(Mine(when, repeats), at) is is_it, (when, repeats)
