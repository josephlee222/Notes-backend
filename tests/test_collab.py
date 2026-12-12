import io
import uuid

from .conftest import login


def _reg(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return {"Authorization": f"Bearer {r.get_json()['token']}"}, r.get_json()["user"]


def _note(client, h, **kw):
    nid = str(uuid.uuid4())
    r = client.put(f"/api/notes/{nid}", headers=h, json=kw)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_note_flags_and_search(client, user_h):
    n = _note(client, user_h, title="Shopping", content="buy milk", archived=True, color="amber",
              is_template=True, locked=True)
    assert (n["archived"], n["color"], n["is_template"], n["locked"]) == (True, "amber", True, True)
    assert n["permission"] == "owner" and n["collaborator_count"] == 0 and n["owner_name"] == "alice"
    _note(client, user_h, title="Other", content="nothing 100%")
    assert [x["title"] for x in client.get("/api/notes?q=MILK", headers=user_h).get_json()["notes"]] == ["Shopping"]
    assert len(client.get("/api/notes?q=100%25", headers=user_h).get_json()["notes"]) == 1
    assert len(client.get("/api/notes?archived=false", headers=user_h).get_json()["notes"]) == 1
    assert len(client.get("/api/notes?is_template=true", headers=user_h).get_json()["notes"]) == 1


def test_user_lock(client, user_h):
    lock = {"salt": "abc", "hash": "def", "iterations": 100000}
    assert client.put("/api/auth/me", headers=user_h, json={"lock": lock}).get_json()["lock"] == lock
    assert client.get("/api/auth/me", headers=user_h).get_json()["lock"] == lock
    assert login(client, "alice", "secret1")  # login works
    assert client.put("/api/auth/me", headers=user_h, json={"lock": None}).get_json()["lock"] is None


def test_collaboration(client, user_h):
    bob_h, bob = _reg(client, "bob")
    carol_h, carol = _reg(client, "carol")
    n = _note(client, user_h, title="Plan", content="v1")
    since_bob = client.get("/api/notes", headers=bob_h).get_json()["server_time"]

    assert client.post(f"/api/notes/{n['id']}/collaborators", headers=bob_h, json={"username": "carol"}).status_code == 404
    r = client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    assert r.status_code == 201
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "carol", "permission": "view"})
    assert client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "nobody"}).status_code == 404

    got = client.get(f"/api/notes?since={since_bob}", headers=bob_h).get_json()["notes"]
    assert got[0]["id"] == n["id"] and got[0]["permission"] == "edit" and got[0]["owner_name"] == "alice"
    assert got[0]["collaborator_count"] == 2
    cl = client.get(f"/api/notes/{n['id']}/collaborators", headers=carol_h).get_json()
    assert {c["username"]: c["permission"] for c in cl["collaborators"]} == {"bob": "edit", "carol": "view"}

    assert client.put(f"/api/notes/{n['id']}", headers=bob_h, json={"content": "v2"}).get_json()["content"] == "v2"
    assert client.put(f"/api/notes/{n['id']}", headers=carol_h, json={"content": "x"}).status_code == 403
    assert client.put(f"/api/notes/{n['id']}", headers=bob_h, json={"deleted": True}).status_code == 403
    assert client.delete(f"/api/notes/{n['id']}", headers=bob_h).status_code == 403
    assert client.post(f"/api/notes/{n['id']}/share", headers=bob_h).status_code == 403
    assert client.get(f"/api/notes/{n['id']}", headers=carol_h).get_json()["permission"] == "view"
    assert client.get(f"/api/notes/{n['id']}/versions", headers=carol_h).status_code == 200

    # presence
    client.post(f"/api/notes/{n['id']}/presence", headers=bob_h)
    p = client.post(f"/api/notes/{n['id']}/presence", headers=user_h).get_json()
    assert [e["username"] for e in p["editors"]] == ["bob"] and p["note"]["content"] == "v2"

    # carol leaves; bob removed by owner -> both get revocation tombstones on since
    since_c = client.get("/api/notes", headers=carol_h).get_json()["server_time"]
    assert client.delete(f"/api/notes/{n['id']}/collaborators/{bob['id']}", headers=carol_h).status_code == 403
    assert client.delete(f"/api/notes/{n['id']}/collaborators/{carol['id']}", headers=carol_h).status_code == 200
    t = client.get(f"/api/notes?since={since_c}", headers=carol_h).get_json()["notes"]
    assert t == [t[0]] and t[0]["revoked"] and t[0]["id"] == n["id"]
    assert client.get(f"/api/notes/{n['id']}", headers=carol_h).status_code == 404
    client.delete(f"/api/notes/{n['id']}/collaborators/{bob['id']}", headers=user_h)
    assert client.get("/api/notes", headers=bob_h).get_json()["notes"] == []


def test_audio_upload(client, user_h):
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 100
    r = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(webm), "voice.webm")},
                    content_type="multipart/form-data")
    assert r.status_code == 201 and r.get_json()["kind"] == "audio" and r.get_json()["url"].endswith(".webm")
    m4a = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 50
    r = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(m4a), "v.m4a")},
                    content_type="multipart/form-data")
    assert r.get_json()["mime_type"] == "audio/mp4"
    assert client.get("/api/auth/me", headers=user_h).get_json()["storage_used"] > 100


def test_admin_stats(client, admin_h, user_h):
    _note(client, user_h, title="hello")
    s = client.get("/api/admin/stats", headers=admin_h).get_json()
    assert s["users_total"] == 2 and s["notes_total"] == 1 and s["users_active_7d"] >= 1
    assert len(s["signups_by_day"]) == 30 and s["signups_by_day"][-1]["count"] == 2
    assert s["notes_by_day"][-1]["count"] == 1
    assert {e["type"] for e in s["recent_activity"]} >= {"signup", "note_created"}
    assert client.get("/api/admin/stats", headers=user_h).status_code == 403


def test_collaborator_cannot_organise_owners_note(app, client, user_h):
    bob_h, _ = _reg(client, "bob")
    n = _note(client, user_h, title="Plan", content="v1", tags=["Work"], color="amber")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    # A sync client sends every field: the text is saved, the owner's settings are left alone.
    r = client.put(f"/api/notes/{n['id']}", headers=bob_h, json={
        "content": "v2", "pinned": True, "archived": True, "color": "blue", "tags": ["Mine"], "is_template": True,
        "locked": True, "reminder_at": "2030-01-01T00:00:00Z", "encrypted": "x"})
    assert r.status_code == 200
    got = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert got["content"] == "v2"
    assert (got["pinned"], got["archived"], got["color"], got["tags"], got["is_template"], got["locked"],
            got["reminder_at"], got["encrypted"]) == (False, False, "amber", ["Work"], False, False, None, None)
    # Bulk organise actions are the owner's too.
    r = client.post("/api/notes/bulk", headers=bob_h, json={"ids": [n["id"]], "action": "pin"}).get_json()
    assert r["notes"] == [] and r["errors"][0]["status"] == 403
    assert client.post("/api/notes/bulk", headers=user_h, json={"ids": [n["id"]], "action": "pin"}).get_json()["notes"]
    # Direct edits (as AI apps make) are refused with a reason, unless nothing owner-only changes.
    from app.models import Note, User
    from app.services import notes as svc
    from app.utils import APIError
    with app.app_context():
        bob = User.query.filter_by(username="bob").first()
        from app.extensions import db
        note = db.session.get(Note, n["id"])
        try:
            svc.edit(bob, note, {"archived": True})
            raise AssertionError("should refuse")
        except APIError as e:
            assert e.status == 403 and "archived" in e.message
        svc.edit(bob, note, {"content": "v3", "tags": ["work"], "pinned": True})  # same values: allowed


TEST_PASSWORD = "secret1"  # the throwaway account the user_h fixture registers


def test_retired_android_app_cannot_write(client, user_h):
    ua = {"User-Agent": "okhttp/4.12.0"}
    nid = str(uuid.uuid4())
    r = client.put(f"/api/notes/{nid}", headers={**user_h, **ua}, json={"title": "x"})
    assert r.status_code == 410 and "retired" in r.get_json()["error"]
    assert client.get("/api/notes", headers={**user_h, **ua}).status_code == 200
    # Signing in still works for the old app (the test account from the user_h fixture).
    sign_in = {"username": "alice", "password": TEST_PASSWORD}
    assert client.post("/api/auth/login", headers=ua, json=sign_in).status_code == 200
    assert client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "x"}).status_code == 201
