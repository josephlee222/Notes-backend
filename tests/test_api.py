import io
import uuid

from PIL import Image

from .conftest import login


def test_health(client):
    assert client.get("/api/health").get_json()["status"] == "ok"


def test_register_login_me(client, user_h):
    r = client.get("/api/auth/me", headers=user_h)
    assert r.get_json()["username"] == "alice"
    assert client.post("/api/auth/register", json={"username": "ALICE", "password": "secret1"}).status_code == 409
    assert client.post("/api/auth/login", json={"username": "alice", "password": "nope"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_change_password(client, user_h):
    r = client.put("/api/auth/me", headers=user_h, json={"current_password": "x", "new_password": "newpass1"})
    assert r.status_code == 403
    r = client.put("/api/auth/me", headers=user_h, json={"current_password": "secret1", "new_password": "newpass1"})
    assert r.status_code == 200
    login(client, "alice", "newpass1")


def test_registration_disabled(app, client):
    app.config["ALLOW_REGISTRATION"] = False
    assert client.get("/api/config").get_json()["allow_registration"] is False
    assert client.post("/api/auth/register", json={"username": "bob", "password": "secret1"}).status_code == 403


def test_notes_crud_and_sync(client, user_h):
    nid = str(uuid.uuid4())
    r = client.put(f"/api/notes/{nid}", headers=user_h, json={
        "title": "Hello", "content": "# hi", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"})
    assert r.status_code == 201
    note = r.get_json()
    assert note["id"] == nid and note["deleted"] is False and note["updated_at"] == "2026-01-01T00:00:00Z"

    listing = client.get("/api/notes", headers=user_h).get_json()
    assert len(listing["notes"]) == 1
    since = listing["server_time"]

    # Older update is ignored, server copy returned
    r = client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "Old", "updated_at": "2025-01-01T00:00:00Z"})
    assert r.status_code == 200 and r.get_json()["title"] == "Hello"

    # Nothing changed since
    assert client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"] == []

    # Newer update wins
    r = client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "New", "updated_at": "2026-02-01T00:00:00Z"})
    assert r.get_json()["title"] == "New"
    changed = client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]
    assert [n["title"] for n in changed] == ["New"]

    # Delete -> tombstone visible via since, hidden from default list
    r = client.delete(f"/api/notes/{nid}", headers=user_h)
    assert r.get_json()["deleted"] is True
    assert client.get("/api/notes", headers=user_h).get_json()["notes"] == []
    tomb = client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]
    assert tomb[0]["deleted"] is True

    # POST without id
    r = client.post("/api/notes", headers=user_h, json={"title": "Server id"})
    assert r.status_code == 201 and uuid.UUID(r.get_json()["id"])


def test_notes_isolated_between_users(client, user_h, admin_h):
    nid = str(uuid.uuid4())
    client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "secret"})
    assert client.get(f"/api/notes/{nid}", headers=admin_h).status_code == 404
    assert client.put(f"/api/notes/{nid}", headers=admin_h, json={"title": "x"}).status_code == 404
    assert client.get("/api/notes", headers=admin_h).get_json()["notes"] == []


def test_upload(client, user_h):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "orange").save(buf, "PNG")
    buf.seek(0)
    r = client.post("/api/uploads", headers=user_h, data={"file": (buf, "pic.png")}, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    url = r.get_json()["url"]
    assert url.startswith("http") and url.endswith(".png")
    path = "/uploads/" + url.rsplit("/", 1)[1]
    got = client.get(path)
    assert got.status_code == 200 and got.mimetype == "image/png"

    bad = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(b"<script>"), "x.png")},
                      content_type="multipart/form-data")
    assert bad.status_code == 415


def test_admin(client, admin_h, user_h):
    assert client.get("/api/admin/users", headers=user_h).status_code == 403
    users = client.get("/api/admin/users", headers=admin_h).get_json()["users"]
    assert {u["username"] for u in users} == {"admin", "alice"}

    r = client.post("/api/admin/users", headers=admin_h, json={"username": "bob", "password": "bobpass", "is_admin": True})
    assert r.status_code == 201
    bob = r.get_json()
    r = client.patch(f"/api/admin/users/{bob['id']}", headers=admin_h, json={"is_admin": False, "password": "bobpass2"})
    assert r.get_json()["is_admin"] is False
    login(client, "bob", "bobpass2")

    alice_id = next(u["id"] for u in users if u["username"] == "alice")
    client.patch(f"/api/admin/users/{alice_id}", headers=admin_h, json={"is_active": False})
    assert client.get("/api/auth/me", headers=user_h).status_code == 403
    assert client.post("/api/auth/login", json={"username": "alice", "password": "secret1"}).status_code == 403

    admin_id = next(u["id"] for u in users if u["username"] == "admin")
    assert client.patch(f"/api/admin/users/{admin_id}", headers=admin_h, json={"is_admin": False}).status_code == 400
    assert client.delete(f"/api/admin/users/{admin_id}", headers=admin_h).status_code == 400
    assert client.delete(f"/api/admin/users/{bob['id']}", headers=admin_h).status_code == 200


def test_cors(client):
    r = client.options("/api/notes", headers={
        "Origin": "https://notes.cat2.link", "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "Authorization"})
    assert r.headers.get("Access-Control-Allow-Origin") == "https://notes.cat2.link"
    r = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in r.headers


def test_sync_finds_a_note_that_was_being_saved_during_the_last_one(app, client, user_h):
    from datetime import timedelta

    from app.extensions import db
    from app.models import Note, utcnow

    app.config["SYNC_OVERLAP"] = 10
    n = client.post("/api/notes", headers=user_h, json={"title": "Slow", "content": ""}).get_json()
    old = client.post("/api/notes", headers=user_h, json={"title": "Old", "content": ""}).get_json()
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    with app.app_context():  # stamped just before that sync, visible just after it
        db.session.get(Note, n["id"]).synced_at = utcnow() - timedelta(seconds=2)
        db.session.get(Note, old["id"]).synced_at = utcnow() - timedelta(seconds=30)
        db.session.commit()
    got = client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]
    assert [x["title"] for x in got] == ["Slow"]
