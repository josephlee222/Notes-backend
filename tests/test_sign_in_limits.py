"""Guessing passwords is slow from anywhere, and never locks the owner out."""
from datetime import timedelta

import pytest

from app import models, utils
from app.config import DEV_SECRET
from app.extensions import db
from app.models import AuthAttempt, McpGrant, OAuthClient, User, utcnow


def sign_in(client, password="x", ip="203.0.113.1", username="alice"):
    return client.post("/api/auth/login", headers={"CF-Connecting-IP": ip},
                       json={"username": username, "password": password})


def test_ipv6_counts_per_64(app, client, user_h):
    app.config["LOGIN_MAX_PER_USERNAME"] = 5
    codes = [sign_in(client, ip=f"2001:db8:1:2::{i:x}").status_code for i in range(1, 8)]
    assert codes == [401] * 5 + [429] * 2
    assert sign_in(client, "secret1", ip="2001:db8:1:3::1").status_code == 200  # the network next door
    with app.test_request_context(headers={"CF-Connecting-IP": "2001:db8:1:2:aaaa:bbbb:cccc:dddd"}):
        assert utils.client_ip() == "2001:db8:1:2::/64"
    for given, counted in (("::ffff:192.0.2.7", "192.0.2.7"), ("192.0.2.7", "192.0.2.7"), ("fe80::1%eth0", "fe80::/64"),
                           ("nonsense", "nonsense")):
        with app.test_request_context(headers={"CF-Connecting-IP": given}):
            assert utils.client_ip() == counted


def test_spread_out_guessing_is_slowed_down(app, client, user_h, monkeypatch):
    app.config.update(LOGIN_MAX_PER_USERNAME_ALL=10, LOGIN_TURN_SECONDS=10)
    home = "192.0.2.10"
    assert sign_in(client, "secret1", ip=home).status_code == 200
    codes = [sign_in(client, ip=f"203.0.113.{i}").status_code for i in range(1, 41)]
    assert codes == [401] * 11 + [429] * 29  # ten to notice it, then one turn
    # The owner's own address isn't slowed down, not even after a typo.
    assert sign_in(client, ip=home).status_code == 401
    assert sign_in(client, "secret1", ip=home).status_code == 200
    # From a new address it takes a short wait, which the answer says.
    r = sign_in(client, "secret1", ip="198.51.100.9")
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 10
    later = utcnow() + timedelta(seconds=11)
    monkeypatch.setattr(models, "utcnow", lambda: later)
    assert sign_in(client, "secret1", ip="198.51.100.9").status_code == 200
    assert sign_in(client, "secret1", ip="198.51.100.9").status_code == 200  # known from now on
    # Other accounts never notice.
    assert sign_in(client, "adminpass", ip="198.51.100.10", username="admin").status_code == 200


def test_two_guesses_cant_share_a_turn(app, user_h):
    with app.test_request_context():
        utils._take_turn("alice", "192.0.2.1", timedelta(seconds=10))
        with pytest.raises(utils.APIError) as e:
            utils._take_turn("alice", "192.0.2.2", timedelta(seconds=10))
        assert e.value.status == 429
        utils._take_turn("bob", "192.0.2.2", timedelta(seconds=10))


def test_known_addresses_are_kept_90_days_and_go_with_the_account(app, client, user_h):
    sign_in(client, "secret1", ip="192.0.2.10")
    sign_in(client, ip="192.0.2.11")

    def kinds(ip):
        with app.app_context():
            return [a.kind for a in AuthAttempt.query.filter_by(username="alice", ip=ip)]
    with app.app_context():
        utils.prune_attempts(utcnow() + timedelta(days=80))
    assert kinds("192.0.2.10") == ["known"] and kinds("192.0.2.11") == []
    with app.app_context():
        utils.prune_attempts(utcnow() + timedelta(days=91))
    assert kinds("192.0.2.10") == []
    sign_in(client, "secret1", ip="192.0.2.10")
    assert client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"}).status_code == 200
    assert kinds("192.0.2.10") == []


def test_current_password_cant_be_guessed_in_settings(app, client, user_h):
    app.config["LOGIN_MAX_PER_USERNAME"] = 3
    wrong = {"display_name": "New", "current_password": "x", "new_password": "secret22"}
    assert client.put("/api/auth/me", headers=user_h, json=wrong).status_code == 403
    assert client.get("/api/auth/me", headers=user_h).get_json()["display_name"] is None
    # A right one starts the count again; changing the password and deleting the account share it.
    right = {"current_password": "secret1", "new_password": "secret1"}
    user_h = {"Authorization": "Bearer " + client.put("/api/auth/me", headers=user_h, json=right).get_json()["token"]}
    for _ in range(2):
        assert client.put("/api/auth/me", headers=user_h, json=wrong).status_code == 403
    assert client.delete("/api/auth/me", headers=user_h, json={"password": "x"}).status_code == 403
    r = client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 60
    assert sign_in(client, "secret1").status_code == 200  # signing in is counted apart


def test_unknown_names_take_as_long(client, user_h, monkeypatch):
    checked = []
    real = models.check_password_hash
    monkeypatch.setattr(models, "check_password_hash", lambda h, p: checked.append(h.split("$")[0]) or real(h, p))
    assert sign_in(client).get_json() == sign_in(client, username="nobody").get_json()
    assert len(checked) == 2 and checked[0] == checked[1]  # the same kind of work


def test_new_passwords_have_8_characters(app, client, admin_h, user_h):
    app.config["PASSWORD_MIN_LENGTH"] = 8  # production's value; these tests' own accounts have shorter ones
    says = "Password must be at least 8 characters"
    r = client.post("/api/auth/register", json={"username": "newbie", "password": "1234567"})
    assert r.status_code == 400 and r.get_json()["error"] == says
    r = client.put("/api/auth/me", headers=user_h, json={"current_password": "secret1", "new_password": "1234567"})
    assert r.status_code == 400 and r.get_json()["error"] == says
    r = client.post("/api/admin/users", headers=admin_h, json={"username": "newbie", "password": "1234567"})
    assert r.status_code == 400
    assert sign_in(client, "secret1").status_code == 200  # an older, shorter one keeps working
    assert client.post("/api/auth/register", json={"username": "newbie", "password": "12345678"}).status_code == 201


def test_command_line_reset_ends_old_sessions(app, client, user_h):
    r = app.test_cli_runner().invoke(args=["create-admin", "alice", "--password", "another1"])
    assert r.exit_code == 0, r.output
    assert client.get("/api/auth/me", headers=user_h).status_code == 401


def test_server_wont_start_with_the_built_in_secret(app):
    run = app.test_cli_runner()

    def check(secret, jwt=None):
        app.config.update(SECRET_KEY=secret, JWT_SECRET_KEY=jwt or secret)
        return run.invoke(args=["check-config"])
    assert check("k" * 32).exit_code == 0 and check("k" * 32).output == ""
    r = check("short-but-set")
    assert r.exit_code == 0 and "WARNING" in r.output  # it has always worked, so it goes on working
    for bad in (check(DEV_SECRET), check(DEV_SECRET, "k" * 40), check("k" * 40, DEV_SECRET)):
        assert bad.exit_code == 1 and "openssl rand -hex 32" in bad.output


def test_apps_nobody_connected_are_deleted(app, user_h):
    from app.mcp_auth import prune
    now = utcnow()
    with app.app_context():
        uid = User.query.filter_by(username="alice").one().id
        for cid, days in (("old", 8), ("new", 6), ("used", 500), ("https://a.example/c", 8)):
            db.session.add(OAuthClient(client_id=cid, kind="dcr", name=cid, created_at=now - timedelta(days=days)))
        db.session.add(McpGrant(user_id=uid, kind="oauth", client_id="used", name="used", scopes="notes:read",
                                created_at=now - timedelta(days=500), revoked_at=now - timedelta(days=400)))
        db.session.commit()
        prune(now)
        assert {c.client_id for c in OAuthClient.query} == {"new", "used"}


def test_registering_apps_is_limited_per_day(app, client):
    app.config.update(OAUTH_REGISTER_MAX_PER_DAY=3)
    body = {"redirect_uris": ["https://a.example/cb"]}
    assert [client.post("/oauth/register", json=body).status_code for _ in range(4)] == [201] * 3 + [429]
