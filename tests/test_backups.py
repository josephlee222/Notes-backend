"""Backups that can be trusted, and restoring one: app/backups.py, app/restore.py and the start of entrypoint.sh."""
import io
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta

import pytest
from flask_migrate import upgrade
from PIL import Image as PILImage

from app import backups, create_app, restore
from app.cli import ensure_admin
from app.extensions import db
from app.models import BackupRun, User, utcnow

from .conftest import login
from .test_custom_modules import install, manifest, package

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# A moment of the day when no nightly backup is planned.
EVENING = datetime(2026, 5, 3, 20, 0)


def make_app(data_dir, **config):
    return create_app({
        "TESTING": True, "DATA_DIR": str(data_dir), "SQLALCHEMY_DATABASE_URI": f"sqlite:///{data_dir}/notes.db",
        "UPLOAD_FOLDER": f"{data_dir}/uploads", "MODULES_DIR": f"{data_dir}/modules",
        "BACKUP_DIR": f"{data_dir}/backups", "MODULES_EXT_ORIGIN": "https://notes-ext.example.test",
        "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "adminpass", "THUMBS_IN_BACKGROUND": False, "SYNC_OVERLAP": 0,
        **config})


@pytest.fixture
def app(tmp_path):
    app = make_app(tmp_path / "data")
    with app.app_context():
        db.create_all()
        ensure_admin()
    yield app


def png(n=0):
    buf = io.BytesIO()
    PILImage.effect_noise((60 + n, 40), 90).save(buf, "PNG")
    return buf.getvalue()


def upload(client, h, data):
    r = client.post("/api/uploads", headers=h, data={"file": (io.BytesIO(data), "p.png")},
                    content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["filename"]


def backup(app, trigger="manual"):
    """Run one backup now. Returns (status, error, archive path)."""
    with app.app_context():
        run = BackupRun(status="queued", trigger=trigger)
        db.session.add(run)
        db.session.commit()
        backups.run_backup(run)
        return run.status, run.error, run.location


def runs(app):
    with app.app_context():
        return [r.status for r in BackupRun.query.order_by(BackupRun.id)]


# ---- When backups run --------------------------------------------------------------------------------------------------

def test_a_backup_cut_off_by_a_restart_does_not_block_the_next(app, client, admin_h):
    app.config["BACKUP_ENABLED"] = False
    with app.app_context():
        db.session.add(BackupRun(status="running", trigger="manual"))
        db.session.commit()
    left = os.path.join(app.config["BACKUP_DIR"], "tmp-cut-off")
    os.makedirs(left)
    assert client.post("/api/admin/backups/run", headers=admin_h).status_code == 409
    with app.app_context():
        backups.maybe_run_backups()  # the worker's first round after the restart
    s = client.get("/api/admin/backups", headers=admin_h).get_json()
    assert s["pending"] is None and s["last"]["status"] == "failed" and "restarted" in s["last"]["error"]
    assert client.post("/api/admin/backups/run", headers=admin_h).status_code == 202
    with app.app_context():
        backups.maybe_run_backups()
    assert runs(app) == ["failed", "success"] and not os.path.exists(left)


def test_a_failed_nightly_backup_is_tried_again(app, monkeypatch):
    real, works = backups.create_archive, []

    def create(out_dir):
        if not works:
            raise OSError(28, "No space left on device")
        return real(out_dir)

    monkeypatch.setattr(backups, "create_archive", create)
    night = datetime(2026, 5, 3, app.config["BACKUP_HOUR_UTC"], 0, 5)
    with app.app_context():
        minutes = [m for m in range(0, 23 * 60, 5) if backups.maybe_run_backups(night + timedelta(minutes=m))]
        assert minutes == [0, 30, 60, 90, 120, 150]  # the planned run and five more, then not until the next night
        works.append(1)
        night += timedelta(days=1)
        assert [m for m in range(0, 23 * 60, 5) if backups.maybe_run_backups(night + timedelta(minutes=m))] == [0]


def test_a_night_missed_while_the_server_was_down_is_made_up_for(app):
    night = datetime(2026, 5, 3, app.config["BACKUP_HOUR_UTC"], 0, 5)
    with app.app_context():
        assert backups.maybe_run_backups(night) == 1
        assert backups.maybe_run_backups(night + timedelta(hours=23)) == 0
        assert backups.maybe_run_backups(night + timedelta(days=2, hours=3)) == 1  # back three hours too late
        assert backups.maybe_run_backups(night + timedelta(days=2, hours=4)) == 0


def test_admins_see_when_the_last_good_backup_is_too_old(app, client, admin_h):
    def overdue():
        return client.get("/api/admin/backups", headers=admin_h).get_json()["overdue"]

    assert overdue() is False  # a new server
    with app.app_context():
        User.query.update({"created_at": utcnow() - timedelta(days=3)})
        db.session.commit()
    assert overdue() is True  # three days, and never a backup
    with app.app_context():
        old = utcnow() - timedelta(hours=37)
        db.session.add(BackupRun(status="success", trigger="schedule", created_at=old, finished_at=old))
        db.session.add(BackupRun(status="failed", trigger="schedule", finished_at=utcnow()))
        db.session.commit()
    assert overdue() is True
    assert backup(app)[0] == "success"
    assert overdue() is False


# ---- What is in them ---------------------------------------------------------------------------------------------------

def test_a_damaged_database_fails_the_backup(app, client, admin_h):
    for i in range(200):
        client.post("/api/notes", headers=admin_h, json={"title": f"n{i}", "content": "text " * 100})
    path = os.path.join(app.config["DATA_DIR"], "notes.db")
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    root, size = con.execute("SELECT rootpage FROM sqlite_master WHERE name = 'notes'").fetchone()[0], 4096
    assert con.execute("PRAGMA page_size").fetchone()[0] == size
    con.close()
    with open(path, "r+b") as f:
        f.seek((root - 1) * size + 12)
        f.write(os.urandom(200))
    with app.app_context():
        with pytest.raises(Exception, match="damaged|malformed"):
            os.makedirs(app.config["BACKUP_DIR"], exist_ok=True)
            backups.create_archive(app.config["BACKUP_DIR"])
    assert os.listdir(app.config["BACKUP_DIR"]) == []


def test_a_damaged_search_index_does_not(app, client, admin_h):
    from app.search_index import ensure_search_index

    with app.app_context():
        ensure_search_index()
    client.post("/api/notes", headers=admin_h, json={"title": "one", "content": "some words"})
    con = sqlite3.connect(os.path.join(app.config["DATA_DIR"], "notes.db"))
    con.execute("DELETE FROM notes_fts_data WHERE id > 10")
    con.commit()
    assert "notes_fts" in con.execute("PRAGMA quick_check").fetchone()[0]
    con.close()
    assert backup(app)[0] == "success"  # it is rebuilt at every start


def test_an_upload_being_written_is_left_out(app, client, admin_h):
    data = png()
    name = upload(client, admin_h, data)
    folder, store = app.config["UPLOAD_FOLDER"], os.path.join(app.config["BACKUP_DIR"], "uploads")
    assert set(os.listdir(folder)) <= {name, "thumbs"}  # written under another name first, which is gone now
    with open(os.path.join(folder, "new.png.part"), "wb") as f:
        f.write(data[:100])
    # A store that got half a file from an older version is put right.
    os.makedirs(store)
    with open(os.path.join(store, name), "wb") as f:
        f.write(data[:100])
    status, _, archive = backup(app)
    assert status == "success" and os.listdir(store) == [name]
    assert os.path.getsize(os.path.join(store, name)) == len(data)
    with tarfile.open(archive) as tar:
        assert tar.extractfile("uploads-manifest.txt").read().decode().split() == [name]


def test_a_file_cut_off_on_the_server_does_not_replace_the_copy_in_the_store(app, client, admin_h):
    data = png()
    name = upload(client, admin_h, data)
    assert backup(app)[0] == "success"
    with open(os.path.join(app.config["UPLOAD_FOLDER"], name), "r+b") as f:
        f.truncate(0)
    time.sleep(1.1)
    assert backup(app)[0] == "success"
    assert os.path.getsize(os.path.join(app.config["BACKUP_DIR"], "uploads", name)) == len(data)


def test_an_upload_that_fails_leaves_nothing(app):
    from app.utils import write_upload

    class Broken(io.BytesIO):
        def read(self, *_):
            if self.tell():
                assert not os.path.exists(path)  # half of it is never there under its own name
                raise OSError("connection lost")
            return super().read(10)

    path = os.path.join(app.config["UPLOAD_FOLDER"], "x.png")
    with pytest.raises(OSError):
        write_upload(Broken(b"x" * 100), path)
    assert os.listdir(app.config["UPLOAD_FOLDER"]) == []


def test_an_upload_made_during_the_backup_is_in_it(app, client, admin_h, monkeypatch):
    real, names = backups._snapshot, []

    def snapshot(path):
        names.append(upload(client, admin_h, png()))  # just before the copy, so the copy has its row
        return real(path)

    monkeypatch.setattr(backups, "_snapshot", snapshot)
    archive = backup(app)[2]
    with tarfile.open(archive) as tar:
        assert tar.extractfile("uploads-manifest.txt").read().decode().split() == names


def test_an_upload_deleted_meanwhile_does_not_fail_the_backup(app, client, admin_h, monkeypatch):
    name = upload(client, admin_h, png())
    real = backups._upload_files
    monkeypatch.setattr(backups, "_upload_files", lambda: [*real(), "gone.png"])
    status, _, archive = backup(app)
    assert status == "success"
    with tarfile.open(archive) as tar:
        assert tar.extractfile("uploads-manifest.txt").read().decode().split() == [name]


def test_custom_modules_are_in_the_archive(app, client, admin_h):
    assert install(client, admin_h, package()).status_code == 201
    status, _, archive = backup(app)
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert status == "success"
    assert {"modules/kanban/1.0.0/module.json", "modules/kanban/1.0.0/index.html"} <= set(names)


def test_a_full_disk_is_said_before_starting(app, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(10**9, 10**9 - 10**6, 10**6))
    status, error, _ = backup(app)
    assert status == "failed" and error.startswith("Not enough disk space for a backup: it needs ")
    assert error.endswith("MB and 1 MB is free") and os.listdir(app.config["BACKUP_DIR"]) == []


def test_many_backups_on_one_day_keep_the_nights_before():
    nights = [f"notes-backup-202605{d:02d}-180003.tar.gz" for d in range(1, 21)]
    today = [f"notes-backup-20260521-1{m:02d}000.tar.gz" for m in range(20)]
    gone = backups._outdated([*today, *nights], 14)
    kept = [n for n in [*nights, *today] if n not in gone]
    assert kept == nights[-13:] + today[-14:]
    assert backups._outdated(nights, 14) == nights[:6] and backups._outdated(nights, 0) == []


class Bucket:
    """The few S3 calls backups use."""

    def __init__(self):
        self.files = {}

    def upload_file(self, path, _bucket, key):
        with open(path, "rb") as f:
            self.files[key] = f.read()

    def delete_object(self, Bucket, Key):
        del self.files[Key]

    def list_objects_v2(self, Bucket, Prefix, **_):
        return {"Contents": [{"Key": k, "Size": len(v)} for k, v in self.files.items() if k.startswith(Prefix)]}


def test_a_new_server_does_not_empty_the_bucket(app, client, admin_h, monkeypatch):
    bucket = Bucket()
    app.config.update(BACKUP_S3_BUCKET="b", BACKUP_S3_ACCESS_KEY="k", BACKUP_S3_SECRET_KEY="s", BACKUP_S3_PREFIX="n/")
    monkeypatch.setattr(backups, "_s3", lambda: bucket)
    old = "n/notes-backup-20260101-180000.tar.gz"
    bucket.files.update({old: b"from the server that is gone", "n/uploads/its-picture.png": b"1234"})
    name = upload(client, admin_h, png())
    status, _, location = backup(app)
    assert status == "success" and location.startswith("s3://b/n/notes-backup-")
    assert {old, "n/uploads/its-picture.png", f"n/uploads/{name}"} < set(bucket.files)
    del bucket.files[old]  # once every archive there is one of ours, files nothing needs go
    time.sleep(1.1)
    assert backup(app)[0] == "success"
    assert "n/uploads/its-picture.png" not in bucket.files and f"n/uploads/{name}" in bucket.files


# ---- Restoring ---------------------------------------------------------------------------------------------------------

def start(data_dir):
    """What entrypoint.sh does before it starts the workers and the server. Returns its output."""
    with open(os.path.join(ROOT, "entrypoint.sh"), encoding="utf-8") as f:
        script, rest = f.read().split("# Background workers", 1)
    assert "gunicorn" in rest
    env = {**os.environ, "DATA_DIR": str(data_dir), "FLASK_APP": "wsgi.py", "SECRET_KEY": "k" * 32,
           "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "adminpass",
           "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}
    r = subprocess.run(["sh", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout + r.stderr


def flask(app, *args):
    r = app.test_cli_runner().invoke(args=args)
    return r.exit_code, r.output


LATER = """
import os, sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("PRAGMA journal_mode=WAL")
con.execute("PRAGMA wal_autocheckpoint=0")
con.execute("UPDATE notes SET content = content || hex(randomblob(3000))")
con.execute("INSERT INTO labels_later SELECT hex(randomblob(2000)) FROM notes")
con.commit()
con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
con.execute("UPDATE notes SET content = content || 'later' WHERE rowid % 5 = 0")
con.execute("DELETE FROM notes WHERE rowid % 7 = 0")
con.commit()
os.kill(os.getpid(), 9)
"""


def everything(app, h=None):
    """What a person has: notes, their versions and labels, files, the custom modules' pages and saved data, and what
    waits for an admin."""
    c = app.test_client()
    h = h or login(c, "admin", "adminpass")
    notes = {n["id"]: (n["title"], n["content"], n["tags"]) for n in c.get("/api/notes", headers=h).get_json()["notes"]}
    versions = {}
    for i in notes:
        for v in c.get(f"/api/notes/{i}/versions", headers=h).get_json()["versions"]:
            versions[v["id"]] = c.get(f"/api/notes/{i}/versions/{v['id']}", headers=h).get_json()["content"]
    files = {i["filename"]: c.get(f"/uploads/{i['filename']}").data
             for i in c.get("/api/uploads", headers=h).get_json()["images"]}
    found = sorted(n["title"] for n in c.get("/api/notes?q=needle", headers=h).get_json()["notes"])
    page = c.get("/kanban/1.0.0/index.html", headers={"Host": "notes-ext.example.test"})
    module = next((m["policy"] for m in c.get("/api/admin/modules", headers=h).get_json() if m["id"] == "kanban"), None)
    asked = [(a["id"], a["file"]) for a in c.get("/api/admin/module-asks", headers=h).get_json()["asked"]]
    return {"notes": notes, "versions": versions, "files": files, "found": found, "module": module, "asked": asked,
            "page": (page.status_code, page.data)}


@pytest.fixture(scope="module")
def filled(tmp_path_factory):
    """A data folder with notes, versions, files and a custom module, set up by the real entrypoint.sh."""
    data = tmp_path_factory.mktemp("filled") / "srv"
    start(data)
    app = make_app(data, VERSION_INTERVAL_SECONDS=0)
    c = app.test_client()
    h = login(c, "admin", "adminpass")
    names = [upload(c, h, png(i)) for i in range(3)]
    for i in range(40):
        note = c.post("/api/notes", headers=h, json={
            "title": f"n{i}", "content": f"first text {i} ![](/uploads/{names[i % 3]})" + (" needle" if i % 10 == 0 else ""),
            "tags": ["work"]}).get_json()
        c.put(f"/api/notes/{note['id']}", headers=h, json={"content": note["content"] + " edited"})
    assert install(c, h, package(manifest(permissions=["packages"]))).status_code == 201
    c.put("/api/admin/modules/kanban", headers=h, json={"policy": "always_on"})
    c.post("/api/modules/kanban/consent", headers=h, json={"allow": True, "permissions": ["packages"]})
    asked = {"file": (io.BytesIO(package(manifest(id="water"))), "x.zip"), "words": "please"}
    assert c.post("/api/ext/kanban/packages/ask", headers=h, data=asked).status_code == 200
    with app.app_context():
        db.session.execute(db.text("CREATE TABLE labels_later (x)"))
        db.session.commit()
    stop(app)
    return data


@pytest.fixture
def server(filled, tmp_path):
    """(data folder, app) of a server of its own, with that data."""
    data = tmp_path / "srv"
    shutil.copytree(filled, data)
    return data, make_app(data)


def stop(app):
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def break_things(data, app):
    """Life after the backup, ended by a crash that leaves a -wal file: edits, lost files, a new note and picture."""
    c = app.test_client()
    h = login(c, "admin", "adminpass")
    c.post("/api/notes", headers=h, json={"title": "made later", "content": "needle"})
    late = upload(c, h, png(9))
    first = sorted(f for f in os.listdir(data / "uploads") if f not in (late, "thumbs"))[0]
    os.remove(data / "uploads" / first)
    shutil.rmtree(data / "modules")
    stop(app)
    subprocess.run([sys.executable, "-c", LATER, str(data / "notes.db")], check=False)
    assert os.path.getsize(data / "notes.db-wal") > 0
    return late


def test_round_trip_through_entrypoint(server):
    data, app = server
    before = everything(app)
    assert len(before["notes"]) == 40 and len(before["versions"]) >= 40 and len(before["files"]) == 3
    assert before["module"] == "always_on" and before["page"][0] == 200 and len(before["found"]) == 4
    assert before["asked"] == [("water", True)]
    assert backup(app)[0] == "success"
    late = break_things(data, app)

    code, out = flask(app, "restore-backup")
    name = backups.archives(data / "backups")[0]
    assert code == 0 and name in out
    code, out = flask(app, "restore-backup", name)
    assert code == 0 and "40 notes, 1 accounts, 3 files, custom modules: kanban" in out, out
    assert "Nothing has changed yet" in out and (data / "notes.db-wal").exists()  # the app is still running
    out = start(data)
    assert f"[restore] {name} is in place" in out and not (data / "restore").exists()

    again = make_app(data)
    assert everything(again) == before
    con = sqlite3.connect(data / "notes.db")
    assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    con.close()
    # The backup it came from counts as done, not as running for ever.
    s = again.test_client()
    s = s.get("/api/admin/backups", headers=login(s, "admin", "adminpass")).get_json()
    assert s["pending"] is None and s["last"]["status"] == "success"

    # The data from before is beside it, whole, and can be gone back to.
    kept = next(p for p in data.iterdir() if p.name.startswith("before-restore-"))
    assert (kept / "notes.db").exists() and (kept / "notes.db-wal").exists() and (kept / "uploads" / late).exists()
    stop(again)
    code, out = flask(again, "restore-backup", "--undo")
    assert code == 0, out
    assert "is in place" in start(data) and not kept.exists()
    undone = make_app(data)
    assert not list(data.glob("before-restore-*/uploads/" + late))
    c = undone.test_client()
    titles = {n["title"] for n in c.get("/api/notes", headers=login(c, "admin", "adminpass")).get_json()["notes"]}
    assert "made later" in titles and (data / "uploads" / late).exists()


def test_signed_in_devices_get_the_restored_notes(server):
    data, app = server
    c = app.test_client()
    h = login(c, "admin", "adminpass")
    notes = c.get("/api/notes", headers=h).get_json()["notes"]
    first, second = notes[:2]
    live = f"/api/notes/{first['id']}/live"
    editor = {"client": "open-editor", "session": c.post(live, headers=h, json={"client": "open-editor"}).get_json()["session"]}
    name = os.path.basename(backup(app)[2])
    c.put(f"/api/notes/{first['id']}", headers=h, json={"content": "spoilt"})
    c.delete(f"/api/notes/{second['id']}", headers=h)
    since = c.get("/api/notes", headers=h).get_json()["server_time"]  # the device has all of that

    for step in ([name], ["--undo"]):
        assert flask(app, "restore-backup", *step)[0] == 0
        stop(app)
        with app.app_context():
            assert "error" not in restore.swap()
        got = {n["id"]: n for n in c.get("/api/notes", headers=h, query_string={"since": since}).get_json()["notes"]}
        assert len(got) == 40
        restored = step == [name]
        assert (got[first["id"]]["content"] == first["content"]) == restored
        assert got[second["id"]]["deleted"] != restored
        assert c.post(live, headers=h, json=editor).get_json()["reset"] is True
        since = c.get("/api/notes", headers=h).get_json()["server_time"]
        time.sleep(1.1)  # the folders with the data from before are named by the second


def test_old_data_is_removed_after_two_weeks(server):
    data, app = server
    backup(app)
    assert flask(app, "restore-backup", backups.archives(app.config["BACKUP_DIR"])[-1])[0] == 0
    stop(app)
    with app.app_context():
        kept = restore.swap()["kept"]
        assert os.path.isdir(kept) and restore.swap() is None
    assert backup(app)[0] == "success" and os.path.isdir(kept)
    old = time.time() - 15 * 86400
    os.utime(kept, (old, old))
    unused = data / "restore"  # and what a prepared restore that never happened left
    unused.mkdir()
    os.utime(unused, (time.time() - 90000,) * 2)
    time.sleep(1.1)
    assert backup(app)[0] == "success" and not os.path.exists(kept) and not unused.exists()


def test_an_older_database_is_upgraded_and_a_newer_one_refused(tmp_path):
    old = make_app(tmp_path / "old")
    with old.app_context():
        upgrade(revision="365478ef10e2")  # before custom modules, image sizes and more
        db.session.execute(db.text("INSERT INTO users (id, username, password_hash, is_admin, is_active, created_at, "
                                   "updated_at, token_version) VALUES (1, 'ana', 'x', 1, 1, :t, :t, 0)"), {"t": utcnow()})
        db.session.execute(db.text(
            "INSERT INTO notes (id, user_id, title, content, tags, pinned, archived, is_template, purged, created_at, "
            "updated_at, synced_at) VALUES ('a', 1, 'old note', 'needle', '[]', 0, 0, 0, 0, :t, :t, :t)"), {"t": utcnow()})
        db.session.commit()
    stop(old)
    data = tmp_path / "new"
    start(data)
    (data / "backups").mkdir()
    archive = data / "backups" / "notes-backup-20260101-180000.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "old" / "notes.db", arcname="notes.db")
    app = make_app(data)
    code, out = flask(app, "restore-backup", archive.name)
    assert code == 0 and "1 notes, 1 accounts" in out, out
    (data / "modules" / "kept").mkdir(parents=True)  # the backup holds no modules, so these stay
    assert "is in place" in start(data) and (data / "modules" / "kept").exists()
    con = sqlite3.connect(data / "notes.db")
    assert con.execute("SELECT title FROM notes").fetchall() == [("old note",)]
    assert con.execute("SELECT count(*) FROM module_packages").fetchone() == (0,)
    assert con.execute("SELECT count(*) FROM notes_fts WHERE notes_fts MATCH 'needle'").fetchone() == (1,)
    con.close()

    con = sqlite3.connect(tmp_path / "old" / "notes.db")
    con.execute("UPDATE alembic_version SET version_num = 'from2027'")
    con.commit()
    con.close()
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "old" / "notes.db", arcname="notes.db")
    code, out = flask(app, "restore-backup", archive.name)
    assert code == 1 and "newer version of Notes" in out and not (data / "restore").exists()


def test_a_bad_archive_is_refused(server):
    data, app = server
    good = backup(app)[2]
    bad = data / "backups" / "notes-backup-20260101-180000.tar.gz"
    with open(good, "rb") as f:
        body = f.read()
    bad.write_bytes(body[:len(body) // 2])  # cut off
    assert "can't be unpacked" in flask(app, "restore-backup", bad.name)[1]
    time.sleep(1.1)
    assert backup(app)[0] == "success"  # one like that in the folder doesn't stop new backups
    with tarfile.open(bad, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("hello.txt"), io.BytesIO())
    assert "isn't a backup of Notes" in flask(app, "restore-backup", bad.name)[1]
    con = sqlite3.connect(data / "x.db")
    con.execute("CREATE TABLE notes (x)")
    con.close()
    raw = bytearray((data / "x.db").read_bytes())
    raw[4096:4196] = random.randbytes(100)
    (data / "x.db").write_bytes(raw)
    with tarfile.open(bad, "w:gz") as tar:
        tar.add(data / "x.db", arcname="notes.db")
    assert "database in this backup" in flask(app, "restore-backup", bad.name)[1]
    con = sqlite3.connect(data / "x.db")  # one that can still be read, with an index that doesn't fit its table
    with sqlite3.connect(data / "notes.db") as live:
        live.backup(con)
    live.close()
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET sql = replace(sql, '(synced_at)', '(id)') WHERE name = 'ix_notes_synced_at'")
    con.commit()
    con.close()
    with tarfile.open(bad, "w:gz") as tar:
        tar.add(data / "x.db", arcname="notes.db")
    assert "database in this backup is damaged: " in flask(app, "restore-backup", bad.name)[1]
    assert "There is no backup nope" in flask(app, "restore-backup", "nope")[1]
    assert not (data / "restore").exists()


def test_no_room_for_a_restore(server, monkeypatch):
    data, app = server
    backup(app)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(10**9, 10**9 - 10**6, 10**6))
    code, out = flask(app, "restore-backup", backups.archives(app.config["BACKUP_DIR"])[-1])
    assert code == 1 and "Not enough disk space for restoring this backup" in out and not (data / "restore").exists()


def test_files_missing_from_the_store_are_taken_from_the_server_or_named(server):
    data, app = server
    backup(app)
    a, b, c = sorted(os.listdir(data / "backups" / "uploads"))
    os.remove(data / "backups" / "uploads" / a)  # still on the server
    os.remove(data / "backups" / "uploads" / b)
    os.remove(data / "uploads" / b)  # nowhere
    code, out = flask(app, "restore-backup", backups.archives(app.config["BACKUP_DIR"])[-1])
    assert code == 0 and "2 files" in out and f"1 files are missing or incomplete in it: {b}" in out
    assert sorted(os.listdir(data / "restore" / "uploads")) == [a, c]
    code, out = flask(app, "restore-backup", "--cancel")
    assert out == "Cancelled.\n" and not (data / "restore").exists()


def test_a_damaged_database_can_be_replaced(server):
    data, app = server
    before = everything(app)
    name = os.path.basename(backup(app)[2])
    break_things(data, app)
    wal = (data / "notes.db-wal").read_bytes()
    with open(data / "notes.db", "r+b") as f:
        f.write(b"x" * 5000)
    assert flask(app, "restore-backup", name)[0] == 0
    assert "is in place" in start(data)
    assert everything(make_app(data)) == before
    kept = next(data.glob("before-restore-*"))
    assert (kept / "notes.db-wal").read_bytes() == wal  # moved with the database it belongs to


def test_nothing_is_swapped_while_the_old_copy_still_runs(server):
    data, app = server
    name = os.path.basename(backup(app)[2])
    assert flask(app, "restore-backup", name)[0] == 0  # and the app keeps its connections open
    assert f"{name} is ready" in flask(app, "restore-backup")[1]
    out = start(data)
    assert "was NOT put in place. Another copy of the app" in out and not list(data.glob("before-restore-*"))
    stop(app)
    assert "is in place" in start(data)


def test_a_forgotten_restore_is_dropped(server):
    data, app = server
    name = os.path.basename(backup(app)[2])
    assert flask(app, "restore-backup", name)[0] == 0
    stop(app)
    ready = data / "restore" / "ready.json"
    os.utime(ready, (time.time() - 90000,) * 2)
    with app.app_context():
        assert "more than a day ago" in restore.swap()["error"]
    assert not ready.exists() and not list(data.glob("before-restore-*"))


def test_cancelling_a_swap_that_was_cut_off_puts_the_old_data_back(server, monkeypatch):
    data, app = server
    name = os.path.basename(backup(app)[2])
    break_things(data, app)
    old = everything(make_app(shutil.copytree(data, data.parent / "look")))
    assert flask(app, "restore-backup", name)[0] == 0
    real = os.rename

    def rename(a, b):
        if a == str(data / "restore" / "notes.db"):
            raise Killed
        real(a, b)

    monkeypatch.setattr(os, "rename", rename)
    with app.app_context(), pytest.raises(Killed):
        restore.swap()
    monkeypatch.setattr(os, "rename", real)
    assert not (data / "notes.db").exists()
    assert flask(app, "restore-backup", "--cancel") == (0, "Cancelled.\n")
    assert not list(data.glob("before-restore-*")) and not (data / "restore").exists()
    assert "[restore]" not in start(data) and everything(make_app(data)) == old


def notes_in(path):
    con = sqlite3.connect(path)
    rows = con.execute("SELECT id, title, content FROM notes ORDER BY id").fetchall()
    con.close()
    return rows


class Killed(BaseException):
    """The server going away in the middle of something."""


@pytest.mark.parametrize("how", [Killed, OSError])
def test_a_swap_that_stops_half_way_leaves_old_or_new_data_whole(server, monkeypatch, how):
    data, app = server
    new = everything(app)
    backup(app)
    break_things(data, app)
    uploads = sorted(os.listdir(data / "uploads"))
    assert flask(app, "restore-backup", backups.archives(app.config["BACKUP_DIR"])[-1])[0] == 0
    shutil.copytree(data, data.parent / "saved")
    shutil.copytree(data, data.parent / "look")
    old = notes_in(data.parent / "look" / "notes.db")
    assert old != notes_in(data / "restore" / "notes.db")
    real = os.rename
    steps = 0
    for stop_at in range(1, 20):
        shutil.rmtree(data)
        shutil.copytree(data.parent / "saved", data)
        plan = json.loads((data / "restore" / "ready.json").read_text())
        calls = []

        def rename(a, b):
            calls.append((a, b))
            if len(calls) == stop_at:
                raise how("stopped here")
            real(a, b)

        monkeypatch.setattr(os, "rename", rename)
        with app.app_context():
            try:
                result = restore.swap()
            except Killed:
                monkeypatch.setattr(os, "rename", real)
                os.makedirs(data / "uploads", exist_ok=True)  # what the next start does before anything else
                result = restore.swap()
                assert "error" not in result
            finally:
                monkeypatch.setattr(os, "rename", real)
        if len(calls) < stop_at:
            break
        steps = stop_at
        if how is OSError:  # put back as it was
            assert "stopped here" in result["error"] and not os.path.exists(plan["kept"])
            assert notes_in(data / "notes.db") == old
            assert sorted(os.listdir(data / "uploads")) == uploads and not (data / "restore" / "ready.json").exists()
        else:
            assert not (data / "notes.db-wal").exists() and not (data / "restore").exists()
            assert everything(make_app(data)) == new
            assert notes_in(plan["kept"] + "/notes.db") == old
            assert sorted(os.listdir(plan["kept"] + "/uploads")) == uploads
    assert steps == 7  # the database (three files) and the uploads: aside and in; the modules: in (they were gone)
