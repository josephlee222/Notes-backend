"""Text that must not disappear: History when a lot is deleted, notes that are erased, limits, odd input."""
from datetime import timedelta

import pytest

from app import live
from app.extensions import db
from app.models import Note, NoteVersion, utcnow
from app.notes import snapshot

from .test_live import Ed, _note, _reg
from .test_saves import at_once, make


def versions(client, h, nid):
    return [v["content"] for v in client.get(f"/api/notes/{nid}/versions", headers=h).get_json()["versions"]]


def save(client, h, nid, **data):
    r = client.put(f"/api/notes/{nid}", json=data, headers=h)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


# ---- History ---------------------------------------------------------------

def test_history_keeps_what_was_there_before_a_lot_went(client, user_h):
    nid = make(client, user_h, "start")
    save(client, user_h, nid, content="start, a sentence")
    long = "start, a sentence, " + "and much more " * 100
    save(client, user_h, nid, content=long)
    assert versions(client, user_h, nid) == ["start"]  # edits close together share a version
    save(client, user_h, nid, content=long[:-150])
    assert versions(client, user_h, nid) == ["start"]
    save(client, user_h, nid, content="")
    assert versions(client, user_h, nid) == [long[:-150], "start"]
    save(client, user_h, nid, content="x")
    save(client, user_h, nid, content=long)
    save(client, user_h, nid, content=long[:700])
    assert versions(client, user_h, nid)[0] == long
    # The list without the texts, and one of them.
    first = client.get(f"/api/notes/{nid}/versions?brief=1", headers=user_h).get_json()["versions"][0]
    assert first["preview"] == long[:200] and "content" not in first and first["size"] == len(long)
    assert client.get(f"/api/notes/{nid}/versions/{first['id']}", headers=user_h).get_json()["content"] == long
    # One with only a title has nothing more to load: it comes as it is.
    nid = client.post("/api/notes", json={"title": "only a title"}, headers=user_h).get_json()["id"]
    save(client, user_h, nid, title="another")
    [only] = client.get(f"/api/notes/{nid}/versions?brief=1", headers=user_h).get_json()["versions"]
    assert (only["title"], only["content"]) == ("only a title", "") and "preview" not in only


def test_history_of_a_live_session(client, user_h, monkeypatch):
    nid = _note(client, user_h, "before")
    a = Ed(client, user_h, nid)
    a.poll()
    a.type(6, " and after")
    a.poll()
    assert versions(client, user_h, nid) == ["before"]
    a.type(0, "More. ")
    a.poll()
    assert versions(client, user_h, nid) == ["before"]
    # Everything selected and deleted: what was typed in the session is kept.
    sv = a.doc.get_state()
    body = a.doc.get("content", type=live.Text)
    del body[0:len(a.text.encode())]
    a.pending.append(live.base64.b64encode(a.doc.get_update(sv)).decode())
    a.poll()
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == ""
    assert versions(client, user_h, nid) == ["More. before and after", "before"]
    # And one every now and then, however long the session is.
    a.type(0, "again")
    a.poll()
    monkeypatch.setattr(live, "LIVE_VERSION_SECONDS", 0)
    a.type(5, " and again")
    a.poll()
    assert versions(client, user_h, nid) == ["again", "More. before and after", "before"]


def test_old_versions_get_further_apart_instead_of_going(app, client, user_h):
    app.config["MAX_VERSIONS_PER_NOTE"] = 20
    nid = make(client, user_h, "text")
    with app.app_context():
        note, now = db.session.get(Note, nid), utcnow()
        for days in (400, 200, 30, 7):
            db.session.add(NoteVersion(note_id=nid, title="T", content=f"{days} days ago", created_at=now - timedelta(days=days)))
        for i in range(200):  # one busy evening
            note.content = f"evening {i}"
            snapshot(note, now + timedelta(minutes=i), force=True)
        db.session.commit()
        left = [v.content for v in note.versions]
    assert len(left) == 20
    assert left[-4:] == ["7 days ago", "30 days ago", "200 days ago", "400 days ago"]
    evening = [int(c.split()[1]) for c in left[:-4]]
    gaps = [a - b for a, b in zip(evening, evening[1:])]
    assert evening[0] == 199 and max(gaps[:3]) <= 4 and evening[-1] < 60, evening  # wider apart further back


def test_an_app_that_saves_a_lot_doesnt_push_out_what_people_wrote(app, client, user_h):
    """A module or AI app saves a version each time. Of its changes in a row, the ones after the first go first."""
    app.config["MAX_VERSIONS_PER_NOTE"] = 20
    nid = make(client, user_h, "")
    with app.app_context():
        note, now = db.session.get(Note, nid), utcnow()

        def change(text, minutes, source=None):  # the version holds what was there before
            snapshot(note, now + timedelta(minutes=minutes), force=True, source=source)
            note.content = text
        for i in range(10):  # someone writes, for an hour
            change(f"mine {i}", i * 6)
        for i in range(120):  # and then a board takes over, twice a minute
            change(f"board {i}", 60 + i / 2, "Kanban (module)")
        change("mine again", 125)
        change("and more", 131)
        for i in range(120):  # another one after it: its first version is what the person wrote last
            change(f"deck {i}", 140 + i / 2, "Flashcards (module)")
        db.session.commit()
        left = [(v.content, v.source) for v in note.versions]
    assert len(left) == 20
    texts = [t for t, _ in left]
    assert [t for t in texts if "mine" in t or t == "and more"] == \
        ["and more", "mine again"] + [f"mine {i}" for i in reversed(range(10))]
    assert ("and more", "Flashcards (module)") in left and ("mine 9", "Kanban (module)") in left
    assert left[0] == ("deck 118", "Flashcards (module)")


def test_deleted_text_stays_in_history_through_a_long_evening(app, client, user_h):
    nid = make(client, user_h, "text")
    with app.app_context():
        note, now = db.session.get(Note, nid), utcnow()
        for i in range(120):  # ten hours; after the first, two pages are deleted a minute after they were written
            if i == 12:
                note.content = "two pages of text " * 50
                snapshot(note, now + timedelta(minutes=i * 5 - 4), new_content="")
            note.content = f"evening {i}"
            snapshot(note, now + timedelta(minutes=i * 5))
        db.session.commit()
        left = [v.content for v in note.versions]
    assert len(left) == 50 and "two pages of text " * 50 in left


# ---- erasing a note --------------------------------------------------------

@pytest.mark.parametrize("path", ["/permanent", "?permanent=true"])
def test_a_note_with_something_in_it_goes_to_trash_first(client, user_h, path):
    for empty in ("", "- [ ] "):  # a new note, a new checklist
        blank = make(client, user_h, empty, title="")
        assert client.delete(f"/api/notes/{blank}{path}", headers=user_h).get_json()["purged"]

    nid = make(client, user_h, "Family recipes", title="")
    save(client, user_h, nid, content="")  # emptied, and left: the app asks to erase it
    r = client.delete(f"/api/notes/{nid}{path}", headers=user_h).get_json()
    assert r["deleted"] and not r["purged"]
    assert versions(client, user_h, nid) == ["Family recipes"]
    assert client.delete(f"/api/notes/{nid}{path}", headers=user_h).get_json()["purged"]  # from Trash: for good


def test_a_shared_empty_note_is_not_erased(client, user_h):
    bob = _reg(client, "bob")
    nid = make(client, user_h, "", title="")
    client.post(f"/api/notes/{nid}/collaborators", json={"username": "bob"}, headers=user_h)
    r = client.delete(f"/api/notes/{nid}/permanent", headers=user_h).get_json()
    assert r["deleted"] and not r["purged"]
    assert client.get(f"/api/notes/{nid}", headers=bob).status_code == 200


def test_deleted_forever_before_the_server_heard_of_the_trash(client, user_h):
    nid = make(client, user_h, "secret")
    r = client.delete(f"/api/notes/{nid}/permanent?trashed=1", headers=user_h).get_json()
    assert r["purged"] and versions(client, user_h, nid) == []


@pytest.mark.parametrize("how", ["permanent", "bulk", "trash"])
def test_deleted_forever_leaves_nothing_of_the_note(app, client, user_h, how):
    bob = _reg(client, "bob")
    nid = client.post("/api/notes", headers=user_h, json={
        "title": "secret", "content": "secret", "tags": ["secret"], "color": "red", "pinned": True, "archived": True,
        "is_template": True, "reminder_at": "2026-01-01T00:00:00Z"}).get_json()["id"]
    url = f"/api/notes/{nid}"
    client.post(f"{url}/collaborators", json={"username": "bob"}, headers=user_h)
    client.post(f"{url}/comments", json={"body": "secret", "anchor": "secret"}, headers=bob)
    client.post(f"{url}/presence", headers=bob)
    ed = Ed(client, user_h, nid)
    ed.poll()
    ed.type(0, "more ")
    ed.poll()
    client.post(f"{url}/share", headers=user_h)
    with app.app_context():
        n = db.session.get(Note, nid)
        n.ocr_text, n.image_sizes_json, n.created_by_app = "secret", '{"secret.png":[1,1]}', "Secret app"
        n.reminder_sent_at = n.settings_at = utcnow()
        n.saves_json, n.folder = '["secret"]', "secret"
        # A new column needs a value here, or this test wouldn't notice that purge() leaves it.
        empty = {c.key for c in db.inspect(Note).column_attrs if getattr(n, c.key) in (None, "", False, "[]")}
        assert empty == {"deleted_at", "purged", "locked", "encrypted"}
        db.session.commit()
    client.delete(url, headers=user_h)
    if how == "permanent":
        gone = client.delete(f"{url}/permanent", headers=user_h).get_json()
        assert gone["purged"] and gone["comment_count"] == 0 and gone["ocr_text"] is None
    elif how == "bulk":
        client.post("/api/notes/bulk", json={"ids": [nid], "action": "purge"}, headers=user_h)
    else:
        client.delete("/api/trash", headers=user_h)
    with app.app_context():
        n = db.session.get(Note, nid)
        # What is left is what tells other devices that the note is gone. (purge() clears a new column too, or it joins these.)
        kept = {c.key: getattr(n, c.key) for c in db.inspect(Note).column_attrs}
        kept = {k: v for k, v in kept.items() if v not in (None, "", False, "[]")}
        assert set(kept) == {"id", "user_id", "created_at", "updated_at", "edited_at", "synced_at", "deleted_at", "purged"}
        for table in db.metadata.sorted_tables:
            if "note_id" in table.c and table.name != "access_revocations":
                assert db.session.query(table).filter(table.c.note_id == nid).count() == 0, table.name


# ---- limits ----------------------------------------------------------------

def test_long_labels_stay_whole_and_a_rename_never_joins_two(client, user_h):
    a, b = "p/" + "x" * 60 + "/one", "p/" + "x" * 60 + "/two"
    nid = client.post("/api/notes", json={"content": "c", "tags": [a, b]}, headers=user_h).get_json()["id"]
    tags = lambda: client.get(f"/api/notes/{nid}", headers=user_h).get_json()["tags"]
    assert tags() == [a, b]
    assert client.post("/api/tags/rename", json={"from": "p", "to": "parent"}, headers=user_h).get_json()["updated"] == 1
    assert tags() == ["parent" + a[1:], "parent" + b[1:]]
    r = client.post("/api/tags/rename", json={"from": "parent", "to": "y" * 250}, headers=user_h)
    assert r.status_code == 400 and "too long" in r.get_json()["error"]
    assert tags() == ["parent" + a[1:], "parent" + b[1:]]


# ---- odd input -------------------------------------------------------------

def test_odd_input_is_answered_not_a_crash(client, user_h, admin_h):
    nid = make(client, user_h, "text")
    n = f"/api/notes/{nid}"
    for body in ("[1]", '"x"', "5", "{", "\xff"):
        for method, url in (("post", "/api/auth/login"), ("post", "/api/auth/register"), ("put", "/api/auth/me"),
                            ("post", "/api/notes"), ("put", n), ("patch", n), ("patch", n + "/mine"),
                            ("post", "/api/notes/bulk"), ("post", "/api/marketplace"), ("post", "/api/tags/rename"),
                            ("post", n + "/collaborators"), ("post", n + "/comments"), ("post", "/api/notebooks"),
                            ("put", "/api/me/label-prefs"), ("post", "/oauth/register")):
            r = getattr(client, method)(url, data=body.encode("latin-1"), content_type="application/json", headers=user_h)
            assert r.status_code == 400, (method, url, body, r.status_code)
    for method, url, data, status in (
        ("post", "/api/auth/login", {"username": 5, "password": 5}, 400),
        ("post", "/api/auth/login", {"username": "alice", "password": 5}, 401),
        ("post", "/api/auth/register", {"username": "carol", "password": "secret1234", "display_name": 5}, 400),
        ("put", "/api/auth/me", {"display_name": "n" * 61}, 400),
        ("post", "/api/tags/rename", {"from": 5, "to": 6}, 400),
        ("post", "/api/marketplace", {"title": 5, "content": "c", "category": 5}, 400),
        ("post", n + "/collaborators", {"username": 5}, 404),
        ("put", n, {"content": "x", "updated_at": "9999-12-31T23:59:59-10:00"}, 400),
        ("put", n, {"content": "x", "updated_at": "0001-01-01T00:00:00+10:00"}, 400),
        ("put", n, {"deleted": True, "deleted_at": "9999-12-31T00:00:00Z"}, 400),
    ):
        r = getattr(client, method)(url, json=data, headers=user_h)
        assert r.status_code == status, (method, url, data, r.status_code, r.get_json())
    big = "9" * 30
    for url, status in (("/api/notes?since=0001-01-01T00:00:00Z", 400), (f"{n}/versions/{big}", 400),
                        ("/api/notes?q=te%00xt", 200), (f"/api/marketplace?page={big}", 200),
                        ("/api/marketplace?q=%00", 200), ("/api/trash", 200)):
        assert client.get(url, headers=user_h).status_code == status, url
    assert client.delete(f"{n}/collaborators/{big}", headers=user_h).status_code == 400
    assert client.post("/api/notes", headers=user_h).status_code == 201  # nothing sent is still an empty note


def test_half_a_character_is_replaced_not_refused(client, user_h):
    """Half an emoji (some programs cut one in two): the note must save, or it would stay unsynced for good."""
    nid = make(client, user_h, "caf\u00e9 \ud83d", title="T\udc00")
    j = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    assert (j["title"], j["content"]) == ("T\ufffd", "caf\u00e9 \ufffd")
    r = save(client, user_h, nid, content="ok \U0001f600 \ud83d", tags=["a\ud83d"], base_title="T\udc00", base_content="caf\u00e9 \ud83d")
    assert (r["content"], r["tags"]) == ("ok \U0001f600 \ufffd", ["a\ufffd"])


# ---- the same request twice at once ----------------------------------------

def test_the_same_request_twice_at_once(app, client, user_h):
    _reg(client, "bob")
    nid = make(client, user_h, "x")
    at_once(app, [lambda c: c.post(f"/api/notes/{nid}/collaborators", json={"username": "bob"}, headers=user_h)] * 6)
    at_once(app, [lambda c: c.post(f"/api/notes/{nid}/presence", headers=user_h)] * 6)
    item = client.post("/api/marketplace", json={"note_id": nid}, headers=user_h).get_json()["id"]
    at_once(app, [lambda c: c.post(f"/api/marketplace/{item}/install", headers=user_h)] * 8)
    assert client.get(f"/api/marketplace/{item}", headers=user_h).get_json()["installs"] == 8
