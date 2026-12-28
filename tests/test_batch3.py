import io
import os
import tarfile
import uuid
from datetime import timedelta
from unittest import mock

from PIL import Image

from app.backups import maybe_run_backups
from app.extensions import db
from app.models import BackupRun, Note, utcnow
from app.ocr import process_pending_ocr
from app.services import notes as svc

from .acting import as_person


def _reg(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


def _note(client, h, **kw):
    r = client.put(f"/api/notes/{uuid.uuid4()}", headers=h, json=kw)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_many_notes_erased_at_once(client, user_h):
    a, b = _note(client, user_h, title="a"), _note(client, user_h, title="b")
    bob_h = _reg(client, "bob")
    other = _note(client, bob_h, title="bob's")
    client.post(f"/api/notes/{other['id']}/collaborators", headers=bob_h, json={"username": "alice", "permission": "edit"})
    body = {"ids": [a["id"], b["id"], other["id"], str(uuid.uuid4())], "action": "purge"}
    r = client.post("/api/notes/bulk", headers=user_h, json=body).get_json()
    assert all(n["purged"] and n["title"] == "" for n in r["notes"]) and len(r["notes"]) == 2
    assert [(e["id"], e["status"]) for e in r["errors"]] == [(body["ids"][2], 403), (body["ids"][3], 404)]
    r = client.post("/api/notes/bulk", headers=user_h, json=body).get_json()  # once more: the answer had got lost
    assert r["notes"] == [] and [e["status"] for e in r["errors"]] == [410, 410, 403, 404]
    assert client.get(f"/api/notes/{other['id']}", headers=bob_h).get_json()["title"] == "bob's"
    for wrong in ({}, {"ids": [], "action": "purge"}, {"ids": "x", "action": "purge"}, {"ids": [a["id"]], "action": "delete"},
                  {"ids": ["x"] * 501, "action": "purge"}):
        assert client.post("/api/notes/bulk", headers=user_h, json=wrong).status_code == 400


def test_links(client, user_h):
    target = _note(client, user_h, title="Project Plan", content="the plan")
    _note(client, user_h, title="Ref by title", content="see [[project plan]] and [[Other]]")
    _note(client, user_h, title="Ref by id", content=f"see [[{target['id']}|alias]]")
    _note(client, user_h, title="No ref", content="project plan without brackets")
    found = as_person(client, user_h, lambda user: svc.backlinks(user, db.session.get(Note, target["id"])))
    assert {n.title for n in found} == {"Ref by title", "Ref by id"}


def test_encryption(app, client, user_h):
    app.config["VERSION_INTERVAL_SECONDS"] = 0
    n = _note(client, user_h, title="secret", content="plain")
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"content": "plain 2"})
    client.post(f"/api/notes/{n['id']}/share", headers=user_h)
    bob_h = _reg(client, "bob")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob"})
    assert len(client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"]) == 1

    r = client.put(f"/api/notes/{n['id']}", headers=user_h, json={"title": "", "content": "", "encrypted": '{"ct":"abc"}'})
    e = r.get_json()
    assert e["encrypted"] == '{"ct":"abc"}' and e["share_id"] is None and e["collaborator_count"] == 0
    assert client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"] == []
    client.put(f"/api/notes/{n['id']}", headers=user_h, json={"encrypted": '{"ct":"def"}'})
    (v,) = client.get(f"/api/notes/{n['id']}/versions", headers=user_h).get_json()["versions"]
    assert (v["encrypted"], v["title"], v["content"]) == ('{"ct":"abc"}', "", "")
    assert client.post(f"/api/notes/{n['id']}/share", headers=user_h).status_code == 409
    assert client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob"}).status_code == 409
    assert client.get(f"/api/notes/{n['id']}", headers=bob_h).status_code == 404
    assert client.get("/api/notes?q=abc", headers=user_h).get_json()["notes"] == []
    d = client.put(f"/api/notes/{n['id']}", headers=user_h, json={"encrypted": None, "content": "back"}).get_json()
    assert d["encrypted"] is None and d["content"] == "back"


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (30, 30), "white").save(buf, "PNG")
    buf.seek(0)
    return buf


def test_ocr(app, client, user_h):
    up = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "receipt.png")},
                     content_type="multipart/form-data").get_json()
    assert up["ocr_status"] == "pending"
    n = _note(client, user_h, title="Receipt", content=f"![r]({up['url']})")
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    with app.app_context(), mock.patch("app.ocr.extract_text", return_value="TOTAL $42.00 Coffee Shop"):
        assert process_pending_ocr() == 1
    (got,) = client.get("/api/uploads", headers=user_h).get_json()["images"]
    assert got["ocr_status"] == "done" and got["ocr_text"] == "TOTAL $42.00 Coffee Shop"
    changed = client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]
    assert changed[0]["id"] == n["id"] and "Coffee" in changed[0]["ocr_text"]
    assert [x["id"] for x in client.get("/api/notes?q=coffee", headers=user_h).get_json()["notes"]] == [n["id"]]
    # audio is skipped
    a = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(b"OggS" + b"\0" * 40), "v.ogg")},
                    content_type="multipart/form-data").get_json()
    assert a["ocr_status"] == "skipped"


def test_reminders_and_notes_of_a_time(client, user_h):
    soon = (utcnow() + timedelta(days=3)).isoformat() + "Z"
    far = (utcnow() + timedelta(days=90)).isoformat() + "Z"
    _note(client, user_h, title="soon", reminder_at=soon)
    _note(client, user_h, title="far", reminder_at=far)

    def between(days, until):
        start, end = utcnow() + timedelta(days=days), utcnow() + timedelta(days=until)
        reminders = as_person(client, user_h, lambda user: svc.reminders_between(user, start, end))
        written = as_person(client, user_h, lambda user: svc.written_between(user, start, end))
        return [[n.title for n, _ in reminders], [n.title for n in written]]

    assert between(-31, 31) == [["soon"], ["far", "soon"]]
    assert between(80, 100) == [["far"], []]


def test_publishing_a_template_keeps_its_labels_private(client, user_h):
    tpl = _note(client, user_h, title="Letter", content="Dear", is_template=True, tags=["Divorce lawyer"])
    item = client.post("/api/marketplace", headers=user_h, json={"note_id": tpl["id"]}).get_json()
    assert item["tags"] == []
    url = f"/api/marketplace/{item['id']}"
    client.put(f"/api/notes/{tpl['id']}", headers=user_h, json={"content": "Dear all"})
    synced = client.put(url, headers=user_h, json={"resync": True}).get_json()
    assert synced["content"] == "Dear all" and synced["tags"] == []
    assert client.get("/api/marketplace?q=divorce", headers=user_h).get_json()["total"] == 0
    # Labels chosen for the template itself are published, and stay when the note is copied again.
    client.put(url, headers=user_h, json={"tags": ["letters"]})
    assert client.put(url, headers=user_h, json={"resync": True}).get_json()["tags"] == ["letters"]


def test_a_published_template_keeps_to_the_limits(client, user_h):
    item = client.post("/api/marketplace", headers=user_h, json={"title": "Letter", "content": "Dear"}).get_json()
    url = f"/api/marketplace/{item['id']}"
    for content, code in (("x" * 200_001, 413), (" ", 400), (["x"], 400)):
        assert client.put(url, headers=user_h, json={"content": content}).status_code == code
    assert client.get(url, headers=user_h).get_json()["content"] == "Dear"


def test_marketplace(client, user_h, admin_h):
    bob_h = _reg(client, "bob")
    r = client.post("/api/marketplace", headers=user_h, json={
        "title": "Weekly plan", "description": "Plan your week", "content": "## Mon\n- [ ] ", "tags": ["plan"],
        "color": "amber", "category": "planning"})
    assert r.status_code == 201
    t = r.get_json()
    assert t["mine"] and t["author_name"] == "alice" and t["installs"] == 0
    tn = _note(client, user_h, title="Study notes", content="# Topic", is_template=True)
    r = client.post("/api/marketplace", headers=user_h, json={"note_id": tn["id"], "category": "study"})
    assert r.status_code == 201 and r.get_json()["content"] == "# Topic"
    assert client.post("/api/marketplace", headers=user_h, json={"title": "x", "content": "y", "category": "bad"}).status_code == 400
    assert client.post("/api/marketplace", headers=bob_h, json={"note_id": tn["id"]}).status_code == 404

    b = client.get("/api/marketplace?sort=new", headers=bob_h).get_json()
    assert b["total"] == 2 and not b["templates"][0]["mine"]
    assert {c["name"]: c["count"] for c in b["categories"]}["planning"] == 1
    assert client.get("/api/marketplace?q=week", headers=bob_h).get_json()["total"] == 1
    assert client.get("/api/marketplace?category=study", headers=bob_h).get_json()["total"] == 1
    assert client.post(f"/api/marketplace/{t['id']}/install", headers=bob_h).get_json()["installs"] == 1
    assert client.get("/api/marketplace", headers=bob_h).get_json()["templates"][0]["id"] == t["id"]  # popular first

    assert client.put(f"/api/marketplace/{t['id']}", headers=bob_h, json={"title": "hack"}).status_code == 403
    assert client.put(f"/api/marketplace/{t['id']}", headers=user_h, json={"title": "Week plan"}).get_json()["title"] == "Week plan"
    assert client.delete(f"/api/marketplace/{t['id']}", headers=bob_h).status_code == 403

    client.post(f"/api/marketplace/{t['id']}/report", headers=bob_h, json={"reason": "spam"})
    adm = client.get("/api/admin/marketplace?reported=true", headers=admin_h).get_json()["templates"]
    assert len(adm) == 1 and adm[0]["report_count"] == 1
    client.patch(f"/api/admin/marketplace/{t['id']}", headers=admin_h, json={"hidden": True})
    assert client.get("/api/marketplace", headers=bob_h).get_json()["total"] == 1
    assert client.get(f"/api/marketplace/{t['id']}", headers=bob_h).status_code == 404
    assert client.get("/api/marketplace/mine", headers=user_h).get_json()["templates"][0]["hidden"] in (True, False)
    assert client.get("/api/admin/marketplace", headers=user_h).status_code == 403
    assert client.delete(f"/api/marketplace/{t['id']}", headers=admin_h).status_code == 200
    assert client.get("/api/admin/stats", headers=admin_h).get_json()["listings_total"] == 1


def test_backups(app, client, admin_h, user_h, tmp_path):
    bdir = tmp_path / "backups"
    app.config.update(BACKUP_DIR=str(bdir), BACKUP_KEEP=2, BACKUP_ENABLED=False)
    _note(client, user_h, title="keep me")
    up1 = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "p.png")},
                      content_type="multipart/form-data").get_json()
    s = client.get("/api/admin/backups", headers=admin_h).get_json()
    assert s["destination"] == "local" and s["last"] is None and not s["enabled"]
    assert client.get("/api/admin/backups", headers=user_h).status_code == 403
    assert client.post("/api/admin/backups/run", headers=admin_h).status_code == 202
    assert client.post("/api/admin/backups/run", headers=admin_h).status_code == 409
    off_hour = utcnow().replace(hour=(app.config["BACKUP_HOUR_UTC"] + 1) % 24)
    with app.app_context():
        maybe_run_backups(now=off_hour)
    s = client.get("/api/admin/backups", headers=admin_h).get_json()
    assert s["last"]["status"] == "success" and s["last"]["size"] > 0 and s["archives"] == 1
    archive = next(f for f in os.listdir(bdir) if f.endswith(".tar.gz"))
    with tarfile.open(bdir / archive) as tar:
        assert sorted(tar.getnames()) == ["notes.db", "uploads-manifest.txt"]
        assert tar.extractfile("uploads-manifest.txt").read().decode().split() == [up1["filename"]]
    assert os.listdir(bdir / "uploads") == [up1["filename"]]
    mtime = os.path.getmtime(bdir / "uploads" / up1["filename"])

    # second run: the existing image is not copied again; a new one is
    client.post("/api/uploads/delete", headers=user_h, json={"ids": [up1["id"]]})
    up2 = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "q.png")},
                      content_type="multipart/form-data").get_json()
    import time
    for _ in range(3):
        time.sleep(1.1)
        with app.app_context():
            db.session.add(BackupRun(status="queued", trigger="manual"))
            db.session.commit()
            maybe_run_backups(now=off_hour)
    # keep=2: the archive that referenced up1 is gone, so up1 is pruned from the store
    assert len([f for f in os.listdir(bdir) if f.endswith(".tar.gz")]) == 2
    assert os.listdir(bdir / "uploads") == [up2["filename"]]
    # nightly schedule runs once in its hour
    app.config["BACKUP_ENABLED"] = True
    with app.app_context():
        at = utcnow().replace(hour=app.config["BACKUP_HOUR_UTC"])
        assert maybe_run_backups(now=at) == 1
        assert maybe_run_backups(now=at) == 0


def test_backup_keeps_shared_upload_once(app, client, admin_h, user_h, tmp_path):
    bdir = tmp_path / "b"
    app.config.update(BACKUP_DIR=str(bdir), BACKUP_KEEP=5, BACKUP_ENABLED=False)
    up = client.post("/api/uploads", headers=user_h, data={"file": (_png(), "p.png")},
                     content_type="multipart/form-data").get_json()
    import time
    for _ in range(3):
        with app.app_context():
            db.session.add(BackupRun(status="queued", trigger="manual"))
            db.session.commit()
            maybe_run_backups(now=utcnow().replace(hour=(app.config["BACKUP_HOUR_UTC"] + 1) % 24))
        time.sleep(1.1)
    assert len([f for f in os.listdir(bdir) if f.endswith(".tar.gz")]) == 3
    assert os.listdir(bdir / "uploads") == [up["filename"]]


def test_admin_activity(client, admin_h, user_h):
    for i in range(5):
        _note(client, user_h, title=f"n{i}")
    first = client.get("/api/admin/activity?limit=3", headers=admin_h).get_json()
    assert len(first["activity"]) == 3 and first["has_more"] and first["total"] == 7
    rest = client.get("/api/admin/activity?limit=10&offset=3", headers=admin_h).get_json()
    assert len(rest["activity"]) == 4 and not rest["has_more"]
    ats = [e["at"] for e in first["activity"] + rest["activity"]]
    assert ats == sorted(ats, reverse=True)
    assert client.get("/api/admin/activity", headers=user_h).status_code == 403


def test_folder_migration(app, tmp_path):
    import json
    import sqlite3

    from flask_migrate import upgrade

    db_path = tmp_path / "m.db"
    from app import create_app
    a = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}", "UPLOAD_FOLDER": str(tmp_path / "u")})
    with a.app_context():
        upgrade(revision="382be305ac15")
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO users (username, password_hash, is_admin, is_active, created_at, updated_at) "
              "VALUES ('u', 'x', 0, 1, '2026-01-01', '2026-01-01')")
    for nid, tags, folder in [("a", '["Work"]', "work"), ("b", '["x"]', "Projects"), ("c", "[]", None)]:
        c.execute("INSERT INTO notes (id, user_id, title, content, pinned, created_at, updated_at, synced_at, tags, "
                  "folder, purged, archived, is_template, locked) VALUES (?, 1, '', '', 0, '2026-01-01', '2026-01-01', "
                  "'2026-01-01', ?, ?, 0, 0, 0, 0)", (nid, tags, folder))
    c.commit()
    c.close()
    with a.app_context():
        upgrade(revision="heads")
    c = sqlite3.connect(db_path)
    rows = {r[0]: (json.loads(r[1]), r[2], r[3]) for r in c.execute("SELECT id, tags, folder, synced_at FROM notes")}
    assert rows["a"][:2] == (["Work"], None) and rows["b"][:2] == (["x", "Projects"], None)
    assert rows["b"][2] > "2026-06" and rows["c"][2].startswith("2026-01-01")
