"""What the web app looks like, the same on all devices of an account (app/appearance.py)."""
import json
import time

import pytest
from flask_migrate import downgrade, upgrade

from app import appearance
from app.extensions import db
from app.models import User

from .conftest import login
from .test_migrations import old  # noqa: F401 (fixture)
from .test_social import _reg

URL = "/api/me/appearance"
LOOK = {"accent": "blue", "tinted": True, "black": False, "font": "inter", "noteFont": "literata", "spacing": "relaxed"}


def now():
    return int(time.time() * 1000)


@pytest.fixture
def put(client, user_h):
    def send(at, look, headers=user_h, **more):
        return client.put(URL, headers=headers, json={"at": at, "look": look, **more})
    return send


@pytest.fixture
def me(client, user_h):
    return lambda: client.get("/api/auth/me", headers=user_h).get_json()["appearance"]


def test_it_is_kept_and_comes_with_the_account(client, user_h, put, me):
    assert me() is None  # nothing was ever chosen
    at = now() - 5000
    r = put(at, LOOK)
    assert (r.status_code, r.get_json()) == (200, {"at": at, "look": LOOK})
    assert me() == {"at": at, "look": LOOK}
    signed_in = client.post("/api/auth/login", json={"username": "alice", "password": "secret1"}).get_json()
    assert signed_in["user"]["appearance"] == {"at": at, "look": LOOK}
    # Changing something else of the account gives it too, and can't change it.
    r = client.put("/api/auth/me", headers=user_h, json={"display_name": "Al", "appearance": {"at": now(), "look": {}}})
    assert r.get_json()["appearance"] == {"at": at, "look": LOOK}
    # As it was from the start is a choice as well, with a time that other devices can go by.
    assert put(at + 1, {}).get_json() == me() == {"at": at + 1, "look": {}}


def test_everybody_has_their_own(client, put, me, admin_h):
    bob = _reg(client, "bob")
    put(10, LOOK)
    assert put(5, {"accent": "red"}, headers=bob).get_json() == {"at": 5, "look": {"accent": "red"}}
    assert me() == {"at": 10, "look": LOOK}
    assert client.put(URL, json={"at": 1, "look": {}}).status_code == 401
    assert client.get(URL, headers=bob).status_code == 405  # it comes with the account
    # What admins see of the users is no place for it.
    users = client.get("/api/admin/users", headers=admin_h).get_json()
    listed = users["users"] if isinstance(users, dict) else users
    assert len(listed) == 3 and not any("appearance" in u for u in listed)


def test_the_newer_change_wins_as_a_whole(put, me):
    put(2000, {"accent": "blue"})
    newest = {"at": 2000, "look": {"accent": "blue"}}
    for at in (0, 1999, 2000):  # one that was offline, and the same moment
        r = put(at, {"font": "inter"})
        assert (r.status_code, r.get_json(), me()) == (200, newest, newest), at
    assert put(2001, {"font": "inter"}).get_json() == me() == {"at": 2001, "look": {"font": "inter"}}


def test_what_a_change_is_not_about_stays_as_another_device_has_it(put, me):
    # Without any there yet, all of it is new to the server.
    assert put(1000, {"accent": "red", "black": True}, changed=["accent"]).get_json()["look"] == {"accent": "red", "black": True}
    put(2000, {"accent": "blue", "black": True, "corners": "round"}, changed=["accent", "corners"])
    # This device hasn't heard of the blue, nor of the corners.
    got = put(3000, {"accent": "red", "spacing": "relaxed"}, changed=["spacing", "black"]).get_json()
    assert got == me() == {"at": 3000, "look": {"accent": "blue", "corners": "round", "spacing": "relaxed"}}
    # An older one still changes nothing, and neither does one about nothing.
    assert put(2500, {"accent": "green"}, changed=["accent"]).get_json() == me() == got
    assert put(3001, {"accent": "green"}, changed=[]).get_json() == me() == {"at": 3001, "look": got["look"]}


def test_the_first_one_is_kept_however_old(put, me):
    assert put(0, {"accent": "red"}).get_json() == me() == {"at": 0, "look": {"accent": "red"}}


def test_a_clock_that_is_ahead_wins_only_once(put, me):
    before = now()
    got = put(before + 10**9, {"accent": "red"}).get_json()
    assert got == me() and before <= got["at"] <= now()
    assert put(10**400, {"accent": "pink"}).get_json()["at"] <= now() + 1
    time.sleep(0.005)
    assert put(now(), {"accent": "teal"}).get_json()["look"] == {"accent": "teal"}


def test_the_servers_clock_was_set_back(put, me, monkeypatch):
    put(now(), {"accent": "red"})
    at = me()["at"]
    monkeypatch.setattr(appearance.time, "time", lambda: 1000.0)
    assert put(at, {"accent": "blue"}).get_json()["look"] == {"accent": "red"}
    # A device that knows the last one and changes it isn't refused for an hour.
    assert put(at + 5000, {"accent": "blue"}).get_json() == me() == {"at": at + 1, "look": {"accent": "blue"}}


@pytest.mark.parametrize("name, good, bad", [
    ("accent", ["blue", "dark-blue-2", "#0a1b2c", "#0A1B2C"], ["#0a1b2", "#0a1b2cff", "blue\n", "", "Blue", "x" * 33, "url(x)", 1, True, None]),
    ("tinted", [True, False], [1, 0, "true", None, []]),
    ("black", [True, False], ["black", 0.5, None, {}]),
    ("font", ["inter", "noto-sans-jp", "x" * 32], ["Inter", "a b", "a;b", "é", "", "#aabbcc", 1, False, None, ["inter"]]),
    ("noteFont", ["app"], ["App", 3, None]),
    ("spacing", ["compact"], [1.15, "1.15", None]),
    # of a newer app:
    ("corners", ["round", 4, 0.5, -1, True, 2**53], ["Round", "a b", "x" * 33, None, [], {}, 2**54, float("nan"), float("inf")]),
])
def test_what_a_field_can_be(put, me, name, good, bad):
    at = 0
    for value in good:
        at += 1
        assert put(at, {name: value}).get_json() == me() == {"at": at, "look": {name: value}}
    for value in bad:
        r = put(at + 1, {"black": True, name: value} if name != "black" else {name: value})
        assert r.status_code == 400 and r.get_json()["error"].startswith(f"{name} must be"), value
    assert me()["at"] == at


def test_what_is_refused(client, user_h, put, me):
    for body in ({}, {"at": 1}, {"look": {}}, {"at": 1, "look": []}, {"at": 1, "look": None}, {"at": 1, "look": "blue"},
                 *({"at": at, "look": {}} for at in (-1, 1.5, 1.0, True, "1", None)), [1], None,
                 *({"at": 1, "look": {}, "changed": changed} for changed in ("accent", {}, [1], [None], True))):
        assert client.put(URL, headers=user_h, json=body).status_code == 400, body
    assert client.put(URL, headers=user_h, data="{", content_type="application/json").status_code == 400
    for name in ("", "a b", "a" * 33, "1a", "__proto__", "a.b", "é"):
        assert put(1, {name: True}).status_code == 400, name
    assert me() is None


def test_it_stays_small(put, me):
    many = {f"field{i}": True for i in range(appearance.MAX_FIELDS)}
    assert put(1, many).get_json()["look"] == many
    assert put(2, {**many, "one": True}).status_code == 400
    long = {f"{i:a>32}".replace("0", "b"): "x" * 32 for i in range(1, 25)}
    assert all(appearance.FIELD.fullmatch(name) for name in long) and len(json.dumps(long)) > appearance.MAX_SIZE
    assert put(2, long).status_code == 400
    assert put(2, {"one": True}, changed=["one"]).status_code == 400  # one more than what is there
    assert me()["at"] == 1


def test_something_else_in_the_database(app, client, user_h, put, me):
    for junk in ("{", "[]", "3", '{"look": {}}', "null", '{"at": "x", "look": {}}', '{"at": 1, "look": 3}'):
        with app.app_context():
            User.query.filter_by(username="alice").one().appearance = junk
            db.session.commit()
        assert me() is None, junk
    assert put(1, LOOK).get_json() == me() == {"at": 1, "look": LOOK}
    login(client, "alice", "secret1")


def test_two_devices_in_the_same_moment(client, user_h, put, me, at_once):
    """The other device's save has to wait for this one, so the older change can't be written over the newer."""
    newer = json.dumps({"at": 9, "look": {"accent": "red"}})
    with at_once(appearance, "of", f"UPDATE users SET appearance = '{newer}'") as came:
        assert put(5, {"accent": "blue"}).get_json() == {"at": 5, "look": {"accent": "blue"}}
    assert came == ["waits"]


def test_the_column_comes_and_goes(old):  # noqa: F811
    before = "d7b3e9a1f5c2"
    upgrade(revision=before)
    upgrade(revision="core@head")
    assert old("SELECT id, appearance FROM users") == [(1, None)]
    old("UPDATE users SET appearance = '{}'")
    downgrade(revision=before)
    assert old("SELECT id, username FROM users") == [(1, "u")]
    assert "appearance" not in str(old("PRAGMA table_info(users)"))
