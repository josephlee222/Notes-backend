import io
import uuid
import zipfile
from datetime import timedelta
from unittest import mock

import pytest
from PIL import Image

from app.extensions import db
from app.models import Note, PushSubscription, User, utcnow
from app.notes import purge_expired_trash
from app.push import send_due_reminders


def _note(client, h, **kw):
    nid = str(uuid.uuid4())
    r = client.put(f"/api/notes/{nid}", headers=h, json=kw)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_tags_and_folders(client, user_h):
    a = _note(client, user_h, title="a", tags=["work", "todo", "Work", " "], folder="Projects")
    # folders are merged into labels; case-insensitive dedupe keeps the first spelling
    assert a["tags"] == ["work", "todo", "Projects"] and a["folder"] is None
    _note(client, user_h, title="b", tags=["todo"])
    t = client.get("/api/tags", headers=user_h).get_json()
    assert {x["name"]: x["count"] for x in t["tags"]} == {"todo": 2, "work": 1, "Projects": 1}
    assert t["folders"] == []
    assert len(client.get("/api/notes?tag=todo", headers=user_h).get_json()["notes"]) == 2
    client.post("/api/tags/rename", headers=user_h, json={"from": "TODO", "to": "tasks"})
    client.delete("/api/tags/WORK", headers=user_h)
    assert client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["tags"] == ["tasks", "Projects"]
    assert client.put(f"/api/notes/{a['id']}", headers=user_h, json={"tags": "nope"}).status_code == 400


def test_old_client_folder_and_nested_labels(client, user_h):
    n = _note(client, user_h, title="n", tags=["Work/Projects", "work/notes"])
    r = client.put(f"/api/notes/{n['id']}", headers=user_h, json={"folder": "work/projects", "title": "n2"}).get_json()
    assert r["tags"] == ["Work/Projects", "work/notes"] and r["folder"] is None
    r = client.put(f"/api/notes/{n['id']}", headers=user_h, json={"folder": "Archive"}).get_json()
    assert r["tags"][-1] == "Archive"
    client.post("/api/tags/rename", headers=user_h, json={"from": "work", "to": "Job"})
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["tags"] == ["Job/Projects", "Job/notes", "Archive"]
    client.delete("/api/tags/job?recursive=true", headers=user_h)
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["tags"] == ["Archive"]


def test_share(client, user_h):
    n = _note(client, user_h, title="Pub", content="hello")
    r = client.post(f"/api/notes/{n['id']}/share", headers=user_h).get_json()
    assert r["url"].endswith("/s/" + r["share_id"])
    pub = client.get(f"/api/shared/{r['share_id']}").get_json()
    assert pub["content"] == "hello" and pub["author_name"] == "alice"
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["share_id"] == r["share_id"]
    client.delete(f"/api/notes/{n['id']}/share", headers=user_h)
    assert client.get(f"/api/shared/{r['share_id']}").status_code == 404


def test_versions(app, client, user_h):
    app.config["VERSION_INTERVAL_SECONDS"] = 0
    n = _note(client, user_h, title="v", content="one")
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"content": "two"})
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"content": "three"})
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"pinned": True})  # no content change
    vs = client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"]
    assert [v["content"] for v in vs] == ["two", "one"]
    r = client.post(f"/api/notes/{n['id']}/versions/{vs[1]['id']}/restore", headers=user_h)
    assert r.get_json()["content"] == "one"
    vs = client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"]
    assert vs[0]["content"] == "three"


def test_version_throttle(client, user_h):
    n = _note(client, user_h, content="one")
    for c in ("two", "three", "four"):
        client.put(f"/api/notes/{n['id']}", headers=user_h, json={"content": c})
    assert len(client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"]) == 1


def test_trash(app, client, user_h):
    a = _note(client, user_h, title="a", content="x")
    b = _note(client, user_h, title="b")
    c = _note(client, user_h, title="c")
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    for n in (a, b, c):
        client.delete(f"/api/notes/{n['id']}", headers=user_h)
    trash = client.get("/api/trash", headers=user_h).get_json()["notes"]
    assert len(trash) == 3 and "purge_at" in trash[0]
    assert client.post(f"/api/notes/{a['id']}/restore", headers=user_h).get_json()["deleted"] is False
    p = client.delete(f"/api/notes/{b['id']}/permanent", headers=user_h).get_json()
    assert p["purged"] and p["title"] == "" and p["deleted"]
    assert client.put(f"/api/notes/{b['id']}", headers=user_h, json={"title": "zombie"}).get_json()["purged"]
    assert client.delete("/api/trash", headers=user_h).get_json() == {"purged": 1}
    changed = {n["id"]: n for n in client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]}
    assert changed[c["id"]]["purged"] and not changed[a["id"]]["deleted"]
    assert client.post(f"/api/notes/{b['id']}/restore", headers=user_h).status_code == 410


def test_trash_auto_purge(app, client, user_h):
    n = _note(client, user_h, title="old")
    client.delete(f"/api/notes/{n['id']}", headers=user_h)
    with app.app_context():
        note = db.session.get(Note, n["id"])
        note.deleted_at = utcnow() - timedelta(days=31)
        db.session.commit()
        assert purge_expired_trash() == 1


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), "orange").save(buf, "PNG")
    buf.seek(0)
    return buf


def test_export_import(client, user_h):
    up = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "p.png")},
                     content_type="multipart/form-data").get_json()
    _note(client, user_h, title="Groceries", content=f"- [ ] milk\n![x]({up['url']})", tags=["home"], folder="Life")
    r = client.get("/api/export", headers=user_h)
    assert r.mimetype == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    names = zf.namelist()
    assert "notes/Groceries.md" in names and f"images/{up['filename']}" in names
    assert "tags:\n- home\n- Life" in zf.read("notes/Groceries.md").decode()

    r = client.post("/api/import", headers=user_h, data={"file": (io.BytesIO(r.data), "e.zip")},
                    content_type="multipart/form-data")
    assert r.get_json() == {"imported": 1}
    notes = client.get("/api/notes", headers=user_h).get_json()["notes"]
    assert len(notes) == 2 and all(n["tags"] == ["home", "Life"] for n in notes)

    md = b"# Plain title\n\nbody"
    r = client.post("/api/import", headers=user_h, data={"file": (io.BytesIO(md), "x.md")},
                    content_type="multipart/form-data")
    assert r.get_json() == {"imported": 1}
    titles = {n["title"] for n in client.get("/api/notes", headers=user_h).get_json()["notes"]}
    assert "Plain title" in titles


def _import(client, headers, *files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files:
            zf.writestr(name, text)
    return client.post("/api/import", headers=headers, data={"file": (io.BytesIO(buf.getvalue()), "notes.zip")},
                       content_type="multipart/form-data")


@pytest.mark.parametrize("bad", ["2020-13-45", "2020-02-30 10:00:00", "soon", '"99/99/9999"', "0x_",
                                 '"0001-01-01T00:00:00+14:00"', '"9999-12-31T23:59:59-12:00"', "[1, 2]",
                                 "!!timestamp soon"])
def test_import_ignores_a_date_that_does_not_exist(client, user_h, bad):
    # One such file used to fail the whole import, or to lose the note's title and labels with the date.
    r = _import(client, user_h,
                ("bad.md", f"---\ntitle: Bad date\ntags: [home]\ncreated_at: {bad}\nreminder_at: {bad}\n---\n\ntext"),
                ("good.md", "---\ntitle: Good date\ncreated_at: 2024-03-05 10:00:00\n---\n\ntext"))
    assert (r.status_code, r.get_json()) == (200, {"imported": 2})
    notes = {n["title"]: n for n in client.get("/api/notes", headers=user_h).get_json()["notes"]}
    assert notes["Good date"]["created_at"].startswith("2024-03-05T10:00:00")
    if bad != "0x_":  # not YAML at all: the text is kept, the front matter isn't read
        assert notes["Bad date"]["tags"] == ["home"] and notes["Bad date"]["content"] == "text"
        assert notes["Bad date"]["reminder_at"] is None
        assert notes["Bad date"]["created_at"] == notes["Bad date"]["updated_at"]  # when it was imported


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"])
def test_a_date_out_of_range_is_refused(client, user_h, value):
    r = client.post("/api/notes", headers=user_h, json={"title": "x", "reminder_at": value})
    assert (r.status_code, r.get_json()["error"]) == (400, "Invalid reminder_at")


def test_quota(client, admin_h, user_h):
    me = client.get("/api/auth/me", headers=user_h).get_json()
    assert me["storage_quota"] == 100 * 1024 * 1024 and me["storage_used"] == 0
    users = client.get("/api/admin/users", headers=admin_h).get_json()["users"]
    alice = next(u for u in users if u["username"] == "alice")
    client.patch(f"/api/admin/users/{alice['id']}", headers=admin_h, json={"storage_quota": 100})
    r = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "p.png")}, content_type="multipart/form-data")
    assert r.status_code == 413
    client.patch(f"/api/admin/users/{alice['id']}", headers=admin_h, json={"storage_quota": None})
    r = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "p.png")}, content_type="multipart/form-data")
    assert r.status_code == 201
    me = client.get("/api/auth/me", headers=user_h).get_json()
    assert me["storage_quota"] is None and me["storage_used"] > 0
    r = client.post("/api/admin/users", headers=admin_h, json={"username": "quser", "password": "qqqqqq", "storage_quota_mb": 5})
    assert r.get_json()["storage_quota"] == 5 * 1024 * 1024


def test_delete_own_account(client, user_h):
    assert client.delete("/api/auth/me", headers=user_h, json={"password": "wrong"}).status_code == 403
    assert client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"}).status_code == 200
    assert client.get("/api/auth/me", headers=user_h).status_code == 401


def test_push_and_reminders(app, client, user_h):
    app.config.update(VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv")
    assert client.get("/api/push/vapid-public-key").get_json()["key"] == "pub"
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}
    assert client.post("/api/push/subscribe", headers=user_h, json={"subscription": sub}).status_code == 201
    past = (utcnow() - timedelta(minutes=1)).isoformat() + "Z"
    future = (utcnow() + timedelta(hours=1)).isoformat() + "Z"
    due = _note(client, user_h, title="Call mom", content="today", reminder_at=past)
    _note(client, user_h, title="later", reminder_at=future)
    with app.app_context(), mock.patch("pywebpush.webpush") as wp:
        assert send_due_reminders() == 1
        payload = wp.call_args.kwargs["data"]
        assert '"note_id": "%s"' % due["id"] in payload and '"/note/%s"' % due["id"] in payload
        assert send_due_reminders() == 0
    n = client.get(f"/api/notes/{due['id']}", headers=user_h).get_json()
    assert n["reminder_sent"] is True
    n = client.put(f"/api/notes/{due['id']}", headers=user_h, json={"reminder_at": future}).get_json()
    assert n["reminder_sent"] is False
    assert client.post("/api/push/unsubscribe", headers=user_h, json={"endpoint": sub["endpoint"]}).status_code == 200
    with app.app_context():
        assert PushSubscription.query.count() == 0
