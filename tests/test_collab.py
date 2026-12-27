import io
import uuid

import pytest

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
    # (the web app tells a person who isn't there from a note that isn't there yet)
    assert client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "nobody"}).get_json()["code"] == "no_user"
    assert "code" not in client.post("/api/notes/not-sent-yet/collaborators", headers=user_h, json={"username": "bob"}).get_json()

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
    assert client.get(f"/api/notes/{n['id']}/versions", headers=carol_h).status_code == 403  # may only view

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


def test_collaborators_organise_shared_notes_their_own_way(app, client, user_h):
    bob_h, _ = _reg(client, "bob")
    n = _note(client, user_h, title="Plan", content="v1", tags=["Work"], color="amber")
    nid = n["id"]
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    before = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    owner_sync = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    bob_sync = client.get("/api/notes", headers=bob_h).get_json()["server_time"]
    # A sync client sends every field: bob's pin, archive, colour, labels and reminder become his own;
    # template, lock and encryption stay the owner's and are ignored.
    r = client.put(f"/api/notes/{nid}", headers=bob_h, json={
        "content": "v1", "pinned": True, "archived": True, "color": "blue", "tags": ["Mine"], "is_template": True,
        "locked": True, "reminder_at": "2030-01-01T00:00:00Z", "encrypted": "x"})
    assert r.status_code == 200
    mine = r.get_json()
    assert (mine["pinned"], mine["archived"], mine["color"], mine["tags"], mine["reminder_at"],
            mine["is_template"], mine["locked"], mine["encrypted"]) == (
        True, True, "blue", ["Mine"], "2030-01-01T00:00:00Z", False, False, None)
    got = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    assert (got["pinned"], got["archived"], got["color"], got["tags"], got["reminder_at"]) == (
        False, False, "amber", ["Work"], None)
    # Only bob's settings changed, so the note didn't change for the owner: same time, not in their delta sync.
    assert got["updated_at"] == before["updated_at"]
    assert client.get(f"/api/notes?since={owner_sync}", headers=user_h).get_json()["notes"] == []
    delta = client.get(f"/api/notes?since={bob_sync}", headers=bob_h).get_json()["notes"]
    assert [d["id"] for d in delta] == [nid] and delta[0]["tags"] == ["Mine"]
    # Bob's list and lists filtered by his labels / archive state use his values.
    assert client.get("/api/notes?tag=Mine", headers=bob_h).get_json()["notes"][0]["id"] == nid
    assert client.get("/api/notes?tag=Mine", headers=user_h).get_json()["notes"] == []
    assert client.get("/api/notes?archived=false", headers=bob_h).get_json()["notes"] == []
    assert [x["id"] for x in client.get("/api/notes?archived=false", headers=user_h).get_json()["notes"]] == [nid]
    assert {"name": "Mine", "count": 1} in client.get("/api/tags", headers=bob_h).get_json()["tags"]
    # Text edits still reach the owner.
    client.put(f"/api/notes/{nid}", headers=bob_h, json={"content": "v2", "tags": ["Mine"]})
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == "v2"
    # Bulk organise actions change only the caller's settings.
    r = client.post("/api/notes/bulk", headers=bob_h, json={"ids": [nid], "action": "unpin"}).get_json()
    assert r["errors"] == [] and r["notes"][0]["pinned"] is False
    client.post("/api/notes/bulk", headers=user_h, json={"ids": [nid], "action": "pin"})
    assert client.get(f"/api/notes/{nid}", headers=bob_h).get_json()["pinned"] is False
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["pinned"] is True
    r = client.post("/api/notes/bulk", headers=bob_h, json={"ids": [nid], "action": "delete"}).get_json()
    assert r["errors"][0]["status"] == 403
    # Renaming a label renames bob's own label on the shared note.
    assert client.post("/api/tags/rename", headers=bob_h, json={"from": "Mine", "to": "Ours"}).get_json()["updated"] == 1
    assert client.get(f"/api/notes/{nid}", headers=bob_h).get_json()["tags"] == ["Ours"]
    # Direct edits (as AI apps make): personal fields are allowed, owner-only ones refused with a reason.
    from app.extensions import db
    from app.models import Note, User
    from app.services import notes as svc
    from app.utils import APIError
    with app.app_context():
        bob = User.query.filter_by(username="bob").first()
        note = db.session.get(Note, nid)
        svc.edit(bob, note, {"archived": False, "color": None})
        try:
            svc.edit(bob, note, {"is_template": True})
            raise AssertionError("should refuse")
        except APIError as e:
            assert e.status == 403 and "is template" in e.message
    got = client.get(f"/api/notes/{nid}", headers=bob_h).get_json()
    assert (got["archived"], got["color"]) == (False, None)
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["color"] == "amber"


def test_view_only_collaborator_settings_and_reminders(app, client, user_h):
    from datetime import timedelta

    from app.models import utcnow
    from app.push import send_due_reminders
    carol_h, _ = _reg(client, "carol")
    n = _note(client, user_h, title="Read me", content="x")
    nid = n["id"]
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "carol", "permission": "view"})
    assert client.put(f"/api/notes/{nid}", headers=carol_h, json={"content": "y"}).status_code == 403
    soon = (utcnow() - timedelta(minutes=1)).isoformat() + "Z"
    r = client.patch(f"/api/notes/{nid}/mine", headers=carol_h,
                     json={"pinned": True, "tags": ["Reading"], "reminder_at": soon, "content": "ignored"})
    assert r.status_code == 200
    got = r.get_json()
    assert got["pinned"] is True and got["tags"] == ["Reading"] and got["content"] == "x"
    cal = client.get("/api/calendar", headers=carol_h).get_json()
    assert [x["id"] for x in cal["reminders"]] == [nid]
    assert client.get("/api/calendar", headers=user_h).get_json()["reminders"] == []
    with app.app_context():
        assert send_due_reminders() == 1
        assert send_due_reminders() == 0
    assert client.get(f"/api/notes/{nid}", headers=carol_h).get_json()["reminder_sent"] is True
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["reminder_sent"] is False
    # The owner's /mine changes the note itself.
    assert client.patch(f"/api/notes/{nid}/mine", headers=user_h, json={"color": "teal"}).get_json()["color"] == "teal"
    assert client.get(f"/api/notes/{nid}", headers=carol_h).get_json()["color"] is None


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


def test_old_versions_of_a_shared_note(app, client, user_h):
    """Someone who may edit sees and restores the versions since they were added. What was taken out before that is
    not theirs to see, and people who may only view get none."""
    app.config["VERSION_INTERVAL_SECONDS"] = 0
    n = _note(client, user_h, title="Offer", content="salary 90k, private")
    url = f"/api/notes/{n['id']}"
    client.patch(url, headers=user_h, json={"content": "the offer"})
    people = {}
    for name, permission in (("bob", "edit"), ("carol", "view")):
        people[name] = _reg(client, name)[0]
        client.post(f"{url}/collaborators", headers=user_h, json={"username": name, "permission": permission})
    client.patch(url, headers=user_h, json={"content": "the offer, sent"})
    client.patch(url, headers=people["bob"], json={"content": "the offer, accepted"})

    def versions(h):
        return {v["content"]: v["id"] for v in client.get(f"{url}/versions", headers=h).get_json()["versions"]}

    everything = versions(user_h)
    assert list(everything) == ["the offer, sent", "the offer", "salary 90k, private"]
    assert versions(people["bob"]) == {k: everything[k] for k in ("the offer, sent", "the offer")}
    private = f"{url}/versions/{everything['salary 90k, private']}"
    assert client.get(private, headers=people["bob"]).status_code == 404
    assert client.post(f"{private}/restore", headers=people["bob"]).status_code == 404
    sent = f"{url}/versions/{everything['the offer, sent']}"
    assert client.post(f"{sent}/restore", headers=people["bob"]).get_json()["content"] == "the offer, sent"
    for path in (f"{url}/versions", f"{url}/versions?brief=1", sent):
        assert client.get(path, headers=people["carol"]).status_code == 403
    assert client.post(f"{sent}/restore", headers=people["carol"]).status_code == 403
    assert client.get(private, headers=user_h).get_json()["content"] == "salary 90k, private"
    assert client.post(f"{private}/restore", headers=user_h).get_json()["content"] == "salary 90k, private"
    # Taken away and added again: from then on.
    bob_id = next(c["user_id"] for c in client.get(f"{url}/collaborators", headers=user_h).get_json()["collaborators"]
                  if c["username"] == "bob")
    client.delete(f"{url}/collaborators/{bob_id}", headers=user_h)
    client.patch(url, headers=user_h, json={"content": "the offer again"})
    client.post(f"{url}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    assert versions(people["bob"]) == {}


@pytest.mark.parametrize("by_admin", [False, True])
def test_notes_of_a_deleted_account_go_from_other_peoples_devices(app, client, user_h, admin_h, by_admin, monkeypatch):
    import os

    from app.models import AccessRevocation

    bob_h, bob = _reg(client, "bob")
    carol_h, _ = _reg(client, "carol")
    a, b, own = (_note(client, user_h, title=t, content="x") for t in ("Plan", "List", "Alone"))
    for n in (a, b):
        client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob"})
    client.post(f"/api/notes/{a['id']}/collaborators", headers=user_h, json={"username": "carol", "permission": "view"})
    kept = _note(client, bob_h, title="Bob's", content="y")
    client.post(f"/api/notes/{kept['id']}/collaborators", headers=bob_h, json={"username": "alice"})
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 100
    up = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(webm), "v.webm")},
                     content_type="multipart/form-data").get_json()
    path = os.path.join(app.config["UPLOAD_FOLDER"], up["filename"])
    alice = client.get("/api/auth/me", headers=user_h).get_json()["id"]
    since = client.get("/api/notes", headers=bob_h).get_json()["server_time"]

    def delete():
        if by_admin:
            return client.delete(f"/api/admin/users/{alice}", headers=admin_h).status_code
        return client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"}).status_code

    # The files are still there when the account can't be deleted after all.
    from app.extensions import db
    with monkeypatch.context() as m:
        m.setattr(app, "testing", False)
        m.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
        commit = db.session.commit

        def full():
            if db.session.deleted:
                raise OSError("disk full")
            commit()
        m.setattr(db.session, "commit", full)
        assert delete() == 500
    assert os.path.exists(path) and client.get(f"/api/notes/{a['id']}", headers=bob_h).status_code == 200

    assert delete() == 200
    assert not os.path.exists(path)
    for h, ids in ((bob_h, {a["id"], b["id"]}), (carol_h, {a["id"]})):
        got = client.get(f"/api/notes?since={since}", headers=h).get_json()["notes"]
        assert {n["id"] for n in got if n.get("revoked") and n["purged"]} == ids
    with app.app_context():
        assert AccessRevocation.query.filter_by(note_id=own["id"]).count() == 0
        assert AccessRevocation.query.filter_by(note_id=kept["id"]).count() == 0
    # An edit from a device that hasn't heard yet doesn't quietly make the note its own.
    late = {"title": "Plan", "content": "x, says bob", "base_title": "Plan", "base_content": "x"}
    assert client.put(f"/api/notes/{a['id']}", headers=bob_h, json=late).status_code == 404
    assert [n["title"] for n in client.get("/api/notes", headers=bob_h).get_json()["notes"]] == ["Bob's"]
