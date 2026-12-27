"""Template marketplace: pages, reports and what an admin does about them."""
import pytest

from .conftest import login


def publish(client, h, title, **over):
    r = client.post("/api/marketplace", headers=h, json={"title": title, "content": "# x", **over})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


@pytest.fixture
def bob_h(client):
    assert client.post("/api/auth/register", json={"username": "bob", "password": "secret1"}).status_code == 201
    return login(client, "bob", "secret1")


def open_reports(client, admin_h):
    return client.get("/api/admin/marketplace?reported=1&hidden=0", headers=admin_h).get_json()


def test_every_template_is_on_one_page(app, client, user_h):
    from app.extensions import db
    from app.models import TemplateListing

    ids = {publish(client, user_h, f"T{i}") for i in range(35)}
    with app.app_context():  # made in the same moment, as by an import: only the id tells them apart
        first = TemplateListing.query.first().created_at
        TemplateListing.query.update({"created_at": first})
        db.session.commit()
    for sort in ("popular", "new"):
        seen = []
        for page in (1, 2, 3, 4):
            r = client.get(f"/api/marketplace?sort={sort}&per_page=10&page={page}", headers=user_h).get_json()
            assert r["total"] == 35 and r["page"] == page and r["per_page"] == 10
            seen += [t["id"] for t in r["templates"]]
        assert len(seen) == 35 and set(seen) == ids


def test_reports_reach_the_admin(client, admin_h, user_h, bob_h):
    bad, good = publish(client, user_h, "Bad"), publish(client, user_h, "Good")
    assert open_reports(client, admin_h)["total"] == 0
    r = client.post(f"/api/marketplace/{bad}/report", headers=bob_h, json={"reason": "Spam or advertising\nbuy this"})
    assert r.status_code == 201
    found = open_reports(client, admin_h)
    assert found["total"] == 1 and found["templates"][0]["id"] == bad and found["templates"][0]["author_name"] == "alice"
    assert [x["reason"] for x in found["templates"][0]["reports"]] == ["Spam or advertising\nbuy this"]
    # Said again: still one report, with the newer reason. An empty one keeps what was said.
    client.post(f"/api/marketplace/{bad}/report", headers=bob_h, json={"reason": "Something else\nworse"})
    client.post(f"/api/marketplace/{bad}/report", headers=bob_h, json={})
    found = open_reports(client, admin_h)["templates"][0]
    assert found["report_count"] == 1 and found["reports"][0]["reason"] == "Something else\nworse"
    # Hidden: nobody sees it any more, and it has a list of its own.
    client.patch(f"/api/admin/marketplace/{bad}", headers=admin_h, json={"hidden": True})
    assert open_reports(client, admin_h)["total"] == 0
    hidden = client.get("/api/admin/marketplace?hidden=1", headers=admin_h).get_json()
    assert [t["id"] for t in hidden["templates"]] == [bad] and hidden["templates"][0]["report_count"] == 1
    assert client.get(f"/api/marketplace/{bad}", headers=bob_h).status_code == 404
    # Shown again, with its reports dealt with.
    client.patch(f"/api/admin/marketplace/{bad}", headers=admin_h, json={"hidden": False, "clear_reports": True})
    assert open_reports(client, admin_h)["total"] == 0
    assert client.get("/api/admin/marketplace?hidden=1", headers=admin_h).get_json()["total"] == 0
    # Dismissed, it can be reported once more.
    client.post(f"/api/marketplace/{good}/report", headers=bob_h, json={"reason": "Spam or advertising"})
    client.patch(f"/api/admin/marketplace/{good}", headers=admin_h, json={"clear_reports": True})
    assert open_reports(client, admin_h)["total"] == 0
    client.post(f"/api/marketplace/{good}/report", headers=bob_h, json={"reason": "Spam or advertising"})
    assert open_reports(client, admin_h)["total"] == 1
    assert client.get("/api/admin/marketplace?reported=1", headers=bob_h).status_code == 403


def test_admins_cannot_shut_themselves_out(client, admin_h):
    me = client.get("/api/auth/me", headers=admin_h).get_json()
    me = (me.get("user") or me)["id"]
    r = client.post("/api/admin/users", headers=admin_h, json={"username": "boss", "password": "secret1", "is_admin": True})
    assert r.status_code == 201
    for body in ({"is_admin": False}, {"is_active": False}):  # also with another admin there
        assert client.patch(f"/api/admin/users/{me}", headers=admin_h, json=body).status_code == 400
    assert client.get("/api/admin/users", headers=admin_h).status_code == 200
    boss = r.get_json()["id"]
    assert client.patch(f"/api/admin/users/{boss}", headers=admin_h, json={"is_admin": False}).status_code == 200


def test_a_changed_template_keeps_to_the_size_of_a_new_one(client, user_h):
    big = "x" * 200_001  # the list sends everyone the whole text of each
    assert client.post("/api/marketplace", headers=user_h, json={"title": "T", "content": big}).status_code == 413
    url = "/api/marketplace/" + client.post("/api/marketplace", headers=user_h, json={"title": "T", "content": "a"}).get_json()["id"]
    assert client.put(url, headers=user_h, json={"content": big}).status_code == 413
    assert client.get(url, headers=user_h).get_json()["content"] == "a"
