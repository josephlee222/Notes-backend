"""GET /api/auth/me renews a sign-in that is a week old, and what ends a sign-in ends the renewed one too."""
import time
from datetime import timedelta

import pytest
from flask_jwt_extended import create_access_token, decode_token

from app.extensions import db
from app.models import McpGrant, McpToken, User

DAY = 24 * 3600


@pytest.fixture
def aged(app, user_h):
    """aged(days): headers with alice's token as it would be that many days after she signed in."""
    def make(days):
        with app.app_context():
            user = User.query.filter_by(username="alice").one()
            then = int(time.time() - days * DAY)
            token = create_access_token(identity=str(user.id), additional_claims={
                "tv": user.token_version or 0, "iat": then, "nbf": then, "exp": then + 30 * DAY})
        return {"Authorization": f"Bearer {token}"}
    return make


def me(client, h):
    return client.get("/api/auth/me", headers=h)


def renewed(client, h):
    return {"Authorization": "Bearer " + me(client, h).get_json()["token"]}


def test_a_week_old_sign_in_is_renewed(app, client, user_h, aged):
    assert "token" not in me(client, user_h).get_json()
    assert "token" not in me(client, aged(6.9)).get_json()
    fresh = renewed(client, aged(29))
    with app.app_context():
        claims = decode_token(fresh["Authorization"][7:])
    assert claims["exp"] - time.time() > 29.9 * DAY
    assert me(client, fresh).get_json()["username"] == "alice" and "token" not in me(client, fresh).get_json()
    assert me(client, aged(31)).status_code == 401  # nobody used it for a month


def test_a_shorter_life_is_renewed_in_time(app, client, aged):
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(days=2)
    assert "token" in me(client, aged(1.1)).get_json() and "token" not in me(client, aged(0.9)).get_json()


def test_sign_out_other_devices_ends_renewed_ones(client, user_h, aged):
    old = aged(10)
    fresh = renewed(client, old)
    here = client.post("/api/auth/logout-all", headers=user_h).get_json()["token"]
    assert me(client, old).status_code == me(client, fresh).status_code == 401
    assert me(client, {"Authorization": f"Bearer {here}"}).status_code == 200


def test_a_new_password_ends_renewed_ones(client, user_h, aged):
    old = aged(10)
    fresh = renewed(client, old)
    assert client.put("/api/auth/me", headers=user_h, json={"current_password": "secret1", "new_password": "secret22"}).status_code == 200
    assert me(client, old).status_code == me(client, fresh).status_code == 401


def test_a_deactivated_account_is_not_renewed(app, client, admin_h, aged):
    old = aged(10)
    fresh = renewed(client, old)
    with app.app_context():
        uid = User.query.filter_by(username="alice").one().id
    assert client.patch(f"/api/admin/users/{uid}", headers=admin_h, json={"is_active": False}).status_code == 200
    for h in (old, fresh):
        r = me(client, h)
        assert r.status_code in (401, 403) and "token" not in r.get_json()


def test_a_password_changed_in_the_middle_ends_the_answer_too(app, client, aged, monkeypatch):
    """The token was checked just before the change: what it is renewed to must not count as the new version."""
    from app import auth

    def change_password_meanwhile(user, plain=auth._me):
        user.token_version = (user.token_version or 0) + 1
        db.session.commit()
        return plain(user)

    old = aged(10)
    monkeypatch.setattr(auth, "_me", change_password_meanwhile)
    fresh = renewed(client, old)
    monkeypatch.undo()
    assert me(client, fresh).status_code == 401


def test_ai_connections_stay_as_they_are(app, client, user_h, aged):
    client.put("/api/mcp/settings", headers=user_h, json={"enabled": True})
    made = client.post("/api/mcp/tokens", headers=user_h, json={"name": "Script", "permissions": ["read"]})
    assert made.status_code == 201, made.get_json()

    def rows():
        with app.app_context():
            return [[tuple(r) for r in db.session.execute(db.select(m.__table__))] for m in (McpGrant, McpToken)]

    before = rows()
    assert before[1]
    renewed(client, aged(10))
    assert rows() == before
    assert me(client, {"Authorization": f"Bearer {made.get_json()['token']}"}).status_code == 401  # and it doesn't sign in here
