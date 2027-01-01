"""Files that nothing uses any more: when they go, everything that keeps them, and the list of where each is used."""
import os
from datetime import datetime, timedelta

import pytest
from flask_migrate import downgrade, upgrade

from app import backups, file_uses, restore, worker
from app.extensions import db
from app.live import _fresh_state
from app.models import (AppSetting, Image, ModuleData, ModuleGalleryItem, Note, NoteCollaborator, NoteComment, NoteLiveDoc,
                        NoteVersion, User, iso, utcnow)

from .acting import restore_version
from .test_file_kinds import picture
from .test_live import Ed
from .test_migrations import old  # noqa: F401 (fixture)
from .test_social import _note, _reg
from .test_upload_safety import upload

# The first night, half an hour after a backup was planned; years ahead, so that nothing the API does is later.
START = datetime(2030, 5, 3, 18, 30)


@pytest.fixture
def nights(app):
    """Lets nights go by, with the clean-up in each. Returns how many files it deleted in all."""
    clock = {"now": START}

    def pass_by(n):
        deleted = 0
        with app.app_context():
            for _ in range(n):
                deleted += file_uses.clean_up(clock["now"])
                clock["now"] += timedelta(days=1)
            db.session.remove()
        return deleted
    pass_by.clock = clock
    return pass_by


@pytest.fixture
def photo(client, user_h):
    return upload(client, user_h, picture("JPEG", (1200, 900)), "beach.jpg")


def there(client, up):
    return client.get(f"/uploads/{up['filename']}").status_code == 200


def text(up):
    return f"before ![beach]({up['url']}) after"


def purge(client, h, note):
    assert client.delete(f"/api/notes/{note['id']}/permanent?trashed=1", headers=h).status_code == 200


def used_in(client, h, up):
    images = client.get("/api/uploads?uses=1", headers=h).get_json()["images"]
    return next(i for i in images if i["id"] == up["id"])


# ---- When a file goes ------------------------------------------------------------------------------------------------

def test_a_file_goes_after_thirty_days_in_which_nothing_used_it(app, client, user_h, nights, photo, caplog):
    note = _note(client, user_h, content=text(photo))
    folder = app.config["UPLOAD_FOLDER"]
    assert len(os.listdir(f"{folder}/thumbs")) == 2
    nights(40)
    assert used_in(client, user_h, photo)["orphaned_at"] is None
    purge(client, user_h, note)
    first = nights.clock["now"]
    assert nights(30) == 0
    row = used_in(client, user_h, photo)
    assert row["used_in"] == [] and row["orphaned_at"] == iso(first) and row["delete_on"] == iso(first + timedelta(days=30))
    assert there(client, photo)
    with caplog.at_level("INFO", logger=file_uses.__name__):
        assert nights(1) == 1
    assert "1 of 1 uploads are used nowhere, 1 of them deleted" in caplog.text
    assert "beach" not in caplog.text and photo["id"] not in caplog.text
    assert not there(client, photo) and os.listdir(folder) == ["thumbs"] and os.listdir(f"{folder}/thumbs") == []
    assert client.get("/api/auth/me", headers=user_h).get_json()["storage_used"] == 0


def test_cut_out_here_and_pasted_in_by_a_phone_that_was_offline_for_three_weeks(client, user_h, nights, photo):
    a, b = _note(client, user_h, title="A", content=text(photo)), _note(client, user_h, title="B", content="to do")
    purge(client, user_h, a)
    assert nights(21) == 0
    # What the phone sends when it is back: typed long ago, on the text of then.
    r = client.put(f"/api/notes/{b['id']}", headers=user_h, json={
        "title": "B", "content": "to do\n" + text(photo), "base_title": "B", "base_content": "to do",
        "updated_at": iso(utcnow() - timedelta(days=20))})
    assert photo["filename"] in r.get_json()["content"]
    assert nights(60) == 0 and there(client, photo)
    assert used_in(client, user_h, photo)["orphaned_at"] is None
    purge(client, user_h, b)  # and the days start anew
    assert nights(30) == 0 and nights(1) == 1


def test_it_stays_when_it_is_put_back_at_the_last_moment(app, client, user_h, nights, photo, monkeypatch):
    note = _note(client, user_h, content="empty")
    assert nights(30) == 0
    real, looks = file_uses._used, []

    def look(**kw):
        used = real(**kw)
        if not looks:  # saved after the notes were read, before the file is deleted
            client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"content": text(photo)})
        looks.append(used)
        return used
    monkeypatch.setattr(file_uses, "_used", look)
    assert nights(1) == 0 and len(looks) == 2 and there(client, photo)
    assert nights(3) == 0 and used_in(client, user_h, photo)["orphaned_at"] is None


def test_the_days_start_anew_after_a_night_without_a_look(app, client, user_h, nights, photo):
    assert nights(29) == 0
    nights.clock["now"] += timedelta(days=1)  # the server was down
    assert nights(30) == 0 and nights(1) == 1

    second = upload(client, user_h, picture("JPEG"), "b.jpg")
    assert nights(29) == 0
    nights.clock["now"] -= timedelta(days=400)  # the clock was wrong
    assert nights(30) == 0 and nights(1) == 1 and not there(client, second)


def test_the_days_start_anew_in_a_restored_backup(app, client, user_h, nights, photo):
    """Devices may have newer notes than the backup, with files that nothing used back then."""
    assert nights(30) == 0
    with app.app_context():
        restore._announce(backups.db_path())
    assert nights(30) == 0 and nights(1) == 1


def test_off(app, client, user_h, nights, photo, monkeypatch):
    assert nights(29) == 0
    app.config["UNUSED_FILES_DAYS"] = 0
    with app.app_context():
        monkeypatch.setattr(file_uses, "_used", lambda: pytest.fail("looked"))
        assert file_uses.clean_up(nights.clock["now"] + timedelta(days=99)) is None
        assert AppSetting.query.count() == 0
    monkeypatch.undo()
    row = used_in(client, user_h, photo)
    assert row["orphaned_at"] is row["delete_on"] is None
    app.config["UNUSED_FILES_DAYS"] = 2  # on again
    assert nights(2) == 0 and nights(1) == 1


def test_once_a_night_after_the_backup(app, client, user_h, photo):
    with app.app_context():
        assert file_uses.clean_up(START) == 0
        for hours in (0, 1, 12, 23):
            assert file_uses.clean_up(START + timedelta(hours=hours)) is None
        assert file_uses.clean_up(START + timedelta(hours=23, minutes=31)) == 0  # 18:01, the next backup's time


def test_the_worker_goes_on_when_it_fails(app, client, user_h, photo, monkeypatch):
    app.config.update(BACKUP_ENABLED=False)
    ocr, looks = [], []

    def broken():
        looks.append(1)
        raise RuntimeError("disk")
    monkeypatch.setattr("app.ocr.process_pending_ocr", lambda limit: ocr.append(1))
    monkeypatch.setattr(file_uses, "_used", broken)
    with app.app_context():
        state = {}
        worker._slow_iteration(state)
        worker._slow_iteration(state)
        assert len(ocr) == 2 and len(looks) == 1  # (not every 30 seconds)
        assert AppSetting.query.count() == 0
        monkeypatch.undo()
        state["files_after"] = 0
        worker._slow_iteration(state)
        assert Image.query.one().orphaned_at


# ---- What keeps a file -----------------------------------------------------------------------------------------------

def in_the_note(client, h, up):
    note = _note(client, h, content=text(up))
    return lambda: purge(client, h, note)


def in_trash(client, h, up):
    note = _note(client, h, content=text(up))
    client.delete(f"/api/notes/{note['id']}", headers=h)
    return lambda: purge(client, h, note)


def in_an_old_version(client, h, up):
    note = _note(client, h, content=text(up))
    client.patch(f"/api/notes/{note['id']}", headers=h, json={"content": "without"})
    return lambda: purge(client, h, note)


def in_a_comment(client, h, up):
    note = _note(client, h, content="x")
    c = client.post(f"/api/notes/{note['id']}/comments", headers=h, json={"body": text(up)}).get_json()
    return lambda: (client.delete(f"/api/notes/{note['id']}/comments/{c['id']}", headers=h),
                    NoteComment.query.delete(), db.session.commit())


def in_a_template(client, h, up):
    r = client.post("/api/marketplace", headers=h, json={"title": "T", "content": text(up), "category": "other"})
    assert r.status_code == 201
    return lambda: client.delete(f"/api/marketplace/{r.get_json()['id']}", headers=h)


def in_somebody_elses_note(client, h, up):
    bob_h = _reg(client, "bob")
    note = _note(client, bob_h, content=f"copied: {up['url'].upper().replace('HTTP', 'http')}")
    return lambda: purge(client, bob_h, note)


def in_what_a_module_keeps(client, h, up):
    db.session.add(ModuleData(user_id=User.query.filter_by(username="alice").one().id, module_id="kanban", key="cover",
                              value_json=f'{{"cover":"{up["filename"]}"}}', size=9))  # the name alone
    db.session.commit()
    return lambda: (ModuleData.query.delete(), db.session.commit())


def put_in_a_gallery(name, content, hidden=False):
    db.session.add(ModuleGalleryItem(module_id="maker", author_id=User.query.filter_by(username=name).one().id, kind="module",
                                     title="Trips", content_json=content, size=len(content), made_with="1.0.0", hidden=hidden))
    db.session.commit()


def in_a_modules_gallery(client, h, up):
    put_in_a_gallery("alice", f'{{"photo":"{up["filename"]}"}}')
    return lambda: (ModuleGalleryItem.query.delete(), db.session.commit())


def in_a_live_session(client, h, up):
    """Typed, and not copied into the note yet."""
    note = _note(client, h, content="x")
    db.session.add(NoteLiveDoc(note_id=note["id"], state=_fresh_state("", "x"), session="s"))
    db.session.commit()
    ed = Ed(client, h, note["id"])
    ed.poll()
    for i, letter in enumerate(up["filename"]):  # letter by letter, so it stands nowhere in the stored bytes
        ed.type(i, letter)
    ed.poll()
    Note.query.update({"content": "x"})
    NoteLiveDoc.query.update({"synced_content": "x"})
    NoteVersion.query.delete()
    db.session.commit()
    return lambda: purge(client, h, note)


PLACES = [in_the_note, in_trash, in_an_old_version, in_a_comment, in_a_template, in_somebody_elses_note,
          in_what_a_module_keeps, in_a_modules_gallery, in_a_live_session]


@pytest.mark.parametrize("place", PLACES, ids=lambda f: f.__name__)
def test_a_file_stays_while_something_names_it(app, client, user_h, nights, photo, place):
    with app.app_context():
        take_out = place(client, user_h, photo)
        assert nights(40) == 0
        assert there(client, photo)
        take_out()
        db.session.remove()
        assert nights(30) == 0 and nights(1) == 1


def test_every_kind_of_column_is_read():
    """_texts() reads every text column. Bytes it can't, apart from live sessions: a new column like those, or of a type
    it has never seen, has to be thought about."""
    other = {(c.table.name, c.name) for t in db.metadata.sorted_tables for c in t.columns
             if not isinstance(c.type, (db.String, db.Integer, db.Boolean, db.DateTime))}
    assert other == {("note_live_docs", "state"), ("note_live_updates", "data")}


def test_people_with_a_locked_note(app, client, user_h, nights, photo, caplog):
    """The server can't tell what is in it."""
    bob_h, eve_h = _reg(client, "bob"), _reg(client, "eve")
    for h in (bob_h, eve_h):
        upload(client, h, picture("JPEG"), "c.jpg")
    note = _note(client, user_h, title="Trip", content="ours")
    client.post(f"/api/notes/{note['id']}/collaborators", headers=user_h, json={"username": "bob"})
    # Bob added his picture; then alice locks the note, which ends the sharing.
    client.put(f"/api/notes/{note['id']}", headers=user_h, json={
        "title": "", "content": "", "locked": True, "encrypted": "E1", "base_title": "Trip", "base_content": "ours"})
    with app.app_context():
        assert NoteCollaborator.query.count() == 0 and db.session.get(Note, note["id"]).encrypted == "E1"
    with caplog.at_level("INFO", logger=file_uses.__name__):
        assert nights(40) == 1  # eve's
    assert "2 were left alone" in caplog.text and there(client, photo)
    # Unlocked again: its locked versions are still there.
    client.put(f"/api/notes/{note['id']}", headers=user_h, json={
        "title": "Trip", "content": "ours", "locked": False, "encrypted": None, "base_encrypted": file_hash("E1")})
    with app.app_context():
        assert db.session.get(Note, note["id"]).encrypted is None
        if NoteVersion.query.filter(NoteVersion.encrypted.isnot(None)).count() == 0:
            db.session.add(NoteVersion(note_id=note["id"], encrypted="E1"))
            db.session.commit()
    assert nights(40) == 0
    with app.app_context():
        NoteVersion.query.delete()
        db.session.commit()
    assert nights(30) == 0 and nights(1) == 2


def file_hash(text):
    from app.locked import text_hash
    return text_hash(text)


def test_a_file_that_is_marked_can_be_used_again(app, client, user_h, nights, photo):
    note = _note(client, user_h, content=text(photo))
    client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"content": "without"})

    def mark():
        with app.app_context():
            Image.query.update({"orphaned_at": START - timedelta(days=99)})
            db.session.commit()
    mark()
    version = client.get(f"/api/notes/{note['id']}/versions", headers=user_h).get_json()["versions"][0]
    assert photo["filename"] in restore_version(client, user_h, note["id"], version["id"])["content"]
    client.delete(f"/api/notes/{note['id']}", headers=user_h)
    mark()
    client.put(f"/api/notes/{note['id']}", headers=user_h, json={"deleted": False})
    assert nights(2) == 0 and used_in(client, user_h, photo)["orphaned_at"] is None
    # An import of a note that was erased finds the file that is still there.
    purge(client, user_h, note)
    mark()
    _note(client, user_h, content=text(photo))
    assert nights(40) == 0 and there(client, photo)


def test_files_with_a_name_of_another_kind_are_left_alone(app, client, user_h, nights, photo):
    with app.app_context():
        Image.query.one().filename = "logo.png"
        db.session.commit()
    assert nights(40) == 0


# ---- Where a file is used, and deleting it ---------------------------------------------------------------------------

def test_where_each_file_is_used(app, client, user_h):
    bob_h = _reg(client, "bob")
    ups = {name: upload(client, user_h, picture("PNG"), f"{name}.png") for name in ("a", "b", "c", "d")}
    a, b, c, d = ups.values()
    note = _note(client, user_h, title="Trip", content=text(a) + text(b) + text(a))
    trashed = _note(client, user_h, title="Old", content=text(a))
    client.delete(f"/api/notes/{trashed['id']}", headers=user_h)
    client.post(f"/api/notes/{note['id']}/comments", headers=user_h, json={"body": text(c)})
    ours = _note(client, bob_h, title="Ours", content=text(a))
    client.post(f"/api/notes/{ours['id']}/collaborators", headers=bob_h, json={"username": "alice"})
    _note(client, bob_h, title="Bob's secret", content=text(b))
    _note(client, bob_h, title="Another secret", content=text(b))
    listing = client.post("/api/marketplace", headers=user_h, json={
        "title": "Packing", "content": text(c), "category": "other"}).get_json()
    client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"content": text(a) + text(d)})
    client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"content": text(a)})
    with app.app_context():
        db.session.add(NoteVersion(note_id=note["id"], content=text(d)))
        db.session.commit()

    r = client.get("/api/uploads?uses=1", headers=user_h)
    data = r.get_json()
    found = {i["original_name"][0]: i["used_in"] for i in data["images"]}
    trip = {"id": note["id"], "title": "Trip", "trashed": False, "shared": False}

    def same(got, *want):
        assert sorted(map(str, got)) == sorted(map(str, want))
    same(found["a"], {"type": "note", **trip}, {"type": "note", "id": trashed["id"], "title": "Old", "trashed": True,
                                      "shared": False},
         {"type": "note", "id": ours["id"], "title": "Ours", "trashed": False, "shared": True})
    same(found["b"], {"type": "other"})  # (alice's note has it in an old version as well)
    same(found["c"], {"type": "comment", **trip}, {"type": "template", "id": listing["id"], "title": "Packing", "mine": True})
    same(found["d"], {"type": "history", **trip})
    assert "secret" not in r.get_data(as_text=True)
    assert set(data["images"][0]) == {"id", "kind", "url", "thumb_url", "filename", "original_name", "mime_type", "size",
                                      "created_at", "orphaned_at", "used_in", "delete_on"}
    assert data["storage_used"] == sum(i["size"] for i in data["images"]) and data["unused_files_days"] == 30
    assert data["storage_quota"]
    # The plain list is as it was, with one more field.
    plain = client.get("/api/uploads", headers=user_h).get_json()
    assert list(plain) == ["images"] and set(plain["images"][0]) == set(a) and "ocr_text" in a and "used_in" not in a


def test_files_in_a_modules_gallery(app, client, user_h):
    """Other people's things count as well: everyone finds them there, as long as no admin hid them."""
    _reg(client, "bob")
    mine, bobs, hidden = (upload(client, user_h, picture("PNG"), f"{name}.png") for name in ("a", "b", "c"))
    with app.app_context():
        put_in_a_gallery("alice", text(mine), hidden=True)
        put_in_a_gallery("bob", text(bobs))
        put_in_a_gallery("bob", text(hidden), hidden=True)
    for up in (mine, bobs):
        assert used_in(client, user_h, up)["used_in"] == [{"type": "module", "id": "maker"}]
    assert used_in(client, user_h, hidden)["used_in"] == [{"type": "other"}]


def test_notes_that_others_can_open_are_marked(client, user_h):
    _reg(client, "bob")
    up = upload(client, user_h, picture("PNG"), "a.png")
    notes = {title: _note(client, user_h, title=title, content=text(up), tags=["Trips/2026"] if title == "public" else [])
             for title in ("mine", "with bob", "link", "public", "binned")}
    for title in ("with bob", "binned"):
        r = client.post(f"/api/notes/{notes[title]['id']}/collaborators", headers=user_h, json={"username": "bob"})
        assert r.status_code in (200, 201)
    client.delete(f"/api/notes/{notes['binned']['id']}", headers=user_h)
    assert client.post(f"/api/notes/{notes['link']['id']}/share", headers=user_h).status_code == 200
    assert client.post("/api/notebooks", headers=user_h, json={"label": "Trips", "slug": "trips"}).status_code == 201

    def shared():
        return {p["title"] for p in used_in(client, user_h, up)["used_in"] if p["shared"]}
    assert shared() == {"with bob", "link", "public"}
    assert client.put("/api/modules/notebooks", headers=user_h, json={"enabled": False}).status_code == 200
    assert shared() == {"with bob", "link"}


def test_deleting_several(app, client, user_h):
    bob_h = _reg(client, "bob")
    a, b, c = (upload(client, user_h, picture("JPEG", (1200, 900)), f"{i}.jpg") for i in range(3))
    bobs = upload(client, bob_h, picture("PNG"), "bob.png")

    def delete(ids):
        return client.post("/api/uploads/delete", headers=user_h, json={"ids": ids})
    r = delete([a["id"], b["id"], bobs["id"], "nothing", b["id"]]).get_json()
    assert sorted(r["deleted"]) == sorted([a["id"], b["id"]]) and r["storage_used"] == c["size"]
    assert [there(client, up) for up in (a, b, c, bobs)] == [False, False, True, True]
    left = {name[:36] for name in os.listdir(os.path.join(app.config["UPLOAD_FOLDER"], "thumbs"))}
    assert left == {c["id"], bobs["id"]}
    assert delete([a["id"]]).get_json()["deleted"] == []
    for wrong in (None, "x", [1], ["x"] * 1001):
        assert delete(wrong).status_code == 400
    assert client.post("/api/uploads/delete", json={"ids": []}).status_code == 401


def test_the_column_comes_and_goes(old):  # noqa: F811
    before = "f3b8d1c6a2e7"
    upgrade(revision=before)
    old("INSERT INTO images (id, user_id, filename, created_at) VALUES ('i', 1, 'i.png', '2026-01-01')")
    upgrade(revision="core@head")
    assert old("SELECT id, orphaned_at FROM images") == [("i", None)]
    old("UPDATE images SET orphaned_at = '2026-02-02'")
    downgrade(revision=before)
    assert old("SELECT * FROM images")[0][:3] == ("i", 1, "i.png")
    assert "orphaned_at" not in str(old("PRAGMA table_info(images)"))
