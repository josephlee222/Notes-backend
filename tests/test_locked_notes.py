"""Locked notes: the server can't read them, so it must never let one edit of a locked note replace another unseen."""
import json
import uuid
from datetime import timedelta

import pytest

from app import live
from app.extensions import db
from app.locked import locked_with_text, text_hash
from app.models import Note, NoteLiveDoc, NoteVersion, User, iso, utcnow

LOCK = {"v": 2, "salt": "a", "iterations": 1, "wrapped": {"iv": "b", "ct": "c"}, "kid": "one"}


def at(seconds=0):
    return iso(utcnow() + timedelta(seconds=seconds))


def put(client, h, nid, **fields):
    """What the web app sends: every field, and the time of the edit."""
    body = {"id": nid, "title": "", "content": "", "pinned": False, "deleted": False, "tags": [], "archived": False,
            "color": None, "is_template": False, "locked": bool(fields.get("encrypted")), "encrypted": None,
            "updated_at": at(), **fields}
    return client.put(f"/api/notes/{nid}", headers=h, json=body)


@pytest.fixture()
def diary(client, user_h):
    nid = str(uuid.uuid4())
    assert put(client, user_h, nid, title="Diary", content="long private text").status_code == 201
    return nid


def lock(client, h, nid, ct="E1", **more):
    r = put(client, h, nid, encrypted=ct, base_title="Diary", base_content="long private text", **more)
    assert r.status_code == 200 and r.get_json()["encrypted"] == ct
    return r.get_json()


@pytest.fixture()
def held(app):
    """What the note's row holds."""
    def read(nid):
        with app.app_context():
            n = db.session.get(Note, nid)
            return n.title, n.content, n.encrypted, n.locked
    return read


@pytest.mark.parametrize("seconds", [5, -3600])  # typed after the lock, or before it on a device that was offline
def test_text_typed_where_the_lock_isnt_known_yet(client, user_h, diary, seconds, held):
    lock(client, user_h, diary)
    r = put(client, user_h, diary, title="Diary", content="long private text, typed on", base_title="Diary",
            base_content="long private text", updated_at=at(seconds))
    assert r.status_code == 409
    d = r.get_json()
    assert d["code"] == "note_conflict" and d["note"]["encrypted"] == "E1"
    assert held(diary) == ("", "", "E1", True)


def test_a_pin_from_there_goes_in_without_the_text(client, user_h, diary, held):
    lock(client, user_h, diary)
    d = put(client, user_h, diary, title="Diary", content="long private text", base_title="Diary",
            base_content="long private text", pinned=True, updated_at=at(5)).get_json()
    assert d["pinned"] and held(diary) == ("", "", "E1", True)


def test_readable_text_never_lands_next_to_the_encrypted_one(app, client, user_h, diary, held):
    # An open editor of an earlier app version: it heard of the lock, and still sends its text with it.
    lock(client, user_h, diary)
    put(client, user_h, diary, title="Diary", content="long private text OK", encrypted="E1", updated_at=at(5))
    assert held(diary) == ("", "", "E1", True)
    assert client.patch(f"/api/notes/{diary}", headers=user_h, json={"content": "x"}).status_code == 409
    client.patch(f"/api/notes/{diary}", headers=user_h, json={"locked": False})
    assert held(diary) == ("", "", "E1", True)
    nid = str(uuid.uuid4())
    put(client, user_h, nid, title="T", content="c", encrypted="E9")
    assert held(nid) == ("", "", "E9", True)
    with app.app_context():
        assert locked_with_text() == 0
    assert client.get("/api/notes?q=private", headers=user_h).get_json()["notes"] == []


def test_two_devices_edit_a_locked_note(client, user_h, diary):
    lock(client, user_h, diary)
    assert put(client, user_h, diary, encrypted="PHONE", base_encrypted=text_hash("E1")).status_code == 200
    for seconds in (5, -60):
        r = put(client, user_h, diary, encrypted="LAPTOP", base_encrypted=text_hash("E1"), updated_at=at(seconds))
        assert r.status_code == 409 and r.get_json()["note"]["encrypted"] == "PHONE"
    # Merged there, and sent again: also from a clock that is behind.
    before = client.get(f"/api/notes/{diary}", headers=user_h).get_json()["updated_at"]
    d = put(client, user_h, diary, encrypted="BOTH", base_encrypted=text_hash("PHONE"), updated_at=at(-60)).get_json()
    assert d["encrypted"] == "BOTH" and d["updated_at"] >= before


def test_an_answer_that_never_came(client, user_h, diary, held):
    # Locked, and edited again before it was heard that the lock had arrived.
    lock(client, user_h, diary)
    assert put(client, user_h, diary, encrypted="E1", base_title="Diary", base_content="long private text").status_code == 200
    assert put(client, user_h, diary, encrypted="E2", base_title="Diary", base_content="long private text",
               sent_hashes=[text_hash("E1")]).status_code == 200
    assert put(client, user_h, diary, encrypted="E3", base_encrypted=text_hash("E1"),
               sent_hashes=[text_hash("E2")]).status_code == 200
    # Unlocked twice, for the same reason.
    for _ in range(2):
        assert put(client, user_h, diary, title="Diary", content="open", base_encrypted=text_hash("E3")).status_code == 200
    assert held(diary) == ("Diary", "open", None, False)


@pytest.mark.parametrize("typed", ["", ", typed on"])
def test_a_lock_whose_answer_never_came_is_taken_off_again(client, user_h, diary, held, typed):
    """The device never heard that the note is locked, so it names the text from before as what its edit was made from."""
    lock(client, user_h, diary)
    base = {"base_title": "Diary", "base_content": "long private text"}
    edit = {"title": "Diary", "content": "long private text" + typed, "sent_hashes": [text_hash("E1")], "updated_at": at(1)}
    for _ in range(2):  # (this answer gets lost too)
        r = put(client, user_h, diary, **edit, **base)
        assert r.status_code == 200, r.get_json()
        assert held(diary) == ("Diary", "long private text" + typed, None, False)
    # What another device writes next stays when it comes a third time.
    assert put(client, user_h, diary, title="Mine", content="new text" + typed, updated_at=at(2),
               base_title="Diary", base_content="long private text" + typed).status_code == 200
    put(client, user_h, diary, **edit, **base)
    assert held(diary)[:2] == ("Mine", "new text" + typed)


def test_locking_a_note_that_was_edited_meanwhile(client, user_h, diary, held):
    put(client, user_h, diary, title="Diary", content="long private text\nmore", base_title="Diary",
        base_content="long private text")
    for seconds in (5, -60):
        r = put(client, user_h, diary, encrypted="E1", base_title="Diary", base_content="long private text",
                updated_at=at(seconds))
        assert r.status_code == 409 and r.get_json()["note"]["content"] == "long private text\nmore"
    r = put(client, user_h, diary, encrypted="E2", base_title="Diary", base_content="long private text\nmore",
            updated_at=at(-60))
    assert r.status_code == 200 and held(diary) == ("", "", "E2", True)


def test_editing_a_locked_note_that_was_unlocked_elsewhere(client, user_h, diary, held):
    lock(client, user_h, diary)
    put(client, user_h, diary, title="Diary", content="open", base_encrypted=text_hash("E1"))
    r = put(client, user_h, diary, encrypted="E2", base_encrypted=text_hash("E1"), updated_at=at(5))
    assert r.status_code == 409 and held(diary) == ("Diary", "open", None, False)
    # Unlocked with other text on two devices.
    r = put(client, user_h, diary, title="Diary", content="open too", base_encrypted=text_hash("E1"), updated_at=at(5))
    assert r.status_code == 409 and held(diary)[1] == "open"


def test_two_devices_lock_the_same_note(client, user_h, diary, held):
    # Each from the readable text, the second with words of its own in it.
    lock(client, user_h, diary)
    for seconds in (5, -60):
        r = put(client, user_h, diary, encrypted="LAPTOP", base_title="Diary", base_content="long private text",
                updated_at=at(seconds))
        assert r.status_code == 409 and r.get_json()["note"]["encrypted"] == "E1"
    assert held(diary) == ("", "", "E1", True)


@pytest.mark.parametrize("locked", [True, False])
def test_an_older_edit_leaves_newer_settings_alone(client, user_h, diary, held, locked):
    # Typed offline (or locked there), and meanwhile the note got a colour on another device.
    if locked:
        lock(client, user_h, diary, updated_at=at(-90))
    base = {"base_encrypted": text_hash("E1")} if locked else {"base_title": "Diary", "base_content": "long private text"}
    client.patch(f"/api/notes/{diary}", headers=user_h, json={"color": "red"})
    before = client.get(f"/api/notes/{diary}", headers=user_h).get_json()["updated_at"]
    d = put(client, user_h, diary, encrypted="E2", updated_at=at(-60), **base).get_json()
    assert held(diary) == ("", "", "E2", True) and d["color"] == "red" and d["updated_at"] >= before


@pytest.mark.parametrize("nothing", [False, 0, "", [], {}])
def test_an_empty_ciphertext_locks_nothing(client, user_h, diary, held, nothing):
    r = put(client, user_h, diary, title="Diary", content="text", encrypted=nothing, base_title="Diary",
            base_content="long private text", updated_at=at(5))
    assert r.status_code == 200 and held(diary) == ("Diary", "text", None, False)


def test_odd_values(client, user_h, diary, held):
    lock(client, user_h, diary)
    for odd in ({"base_encrypted": 7}, {"base_encrypted": text_hash("E1"), "sent_hashes": "E1"}, {"sent_hashes": [None, {}]},
                {"base_content": ["x"]}, {"base_title": 3, "base_encrypted": "x"}):
        assert put(client, user_h, diary, encrypted={"ct": "E2"}, **odd).status_code in (200, 409)
        assert held(diary)[:2] == ("", "")
    assert held(diary)[2] == '{"ct": "E2"}'
    for seconds in (5, -60):
        assert put(client, user_h, diary, encrypted="x" * 5_000_001, updated_at=at(seconds)).status_code == 413


def test_history_of_a_locked_note_is_encrypted(app, client, user_h, diary):
    versions = lambda: client.get(f"/api/notes/{diary}/versions", headers=user_h).get_json()["versions"]  # noqa: E731
    app.config["VERSION_INTERVAL_SECONDS"] = 0
    put(client, user_h, diary, title="Diary", content="other", base_title="Diary", base_content="long private text")
    assert versions()[0]["content"] == "long private text"
    put(client, user_h, diary, encrypted="E1", base_title="Diary", base_content="other")
    assert versions() == []  # nothing readable is left
    put(client, user_h, diary, encrypted="E2", base_encrypted=text_hash("E1"))
    put(client, user_h, diary, encrypted="E3", base_encrypted=text_hash("E2"))
    assert [(v["encrypted"], v["title"], v["content"]) for v in versions()] == [("E2", "", ""), ("E1", "", "")]
    r = client.post(f"/api/notes/{diary}/versions/{versions()[1]['id']}/restore", headers=user_h)
    assert r.get_json()["encrypted"] == "E1" and versions()[0]["encrypted"] == "E3"
    put(client, user_h, diary, title="Diary", content="open", base_encrypted=text_hash("E1"))
    assert versions() == []


@pytest.mark.parametrize("seconds", [5, -60])
def test_a_save_without_a_text_never_unlocks(client, user_h, diary, held, seconds):
    # From a device where the note is still open in live editing, which carries the text.
    lock(client, user_h, diary)
    r = client.put(f"/api/notes/{diary}", headers=user_h, json={
        "id": diary, "pinned": True, "deleted": False, "locked": False, "encrypted": None, "updated_at": at(seconds)})
    assert r.status_code == 409 and r.get_json()["note"]["encrypted"] == "E1" and held(diary) == ("", "", "E1", True)


def test_an_earlier_app_version_that_names_no_base(client, user_h, diary, held):
    """It is taken as it comes, and what it replaces (or what comes too late) is in the history."""
    versions = lambda: [v["encrypted"] for v in client.get(f"/api/notes/{diary}/versions", headers=user_h).get_json()["versions"]]  # noqa: E731
    put(client, user_h, diary, encrypted="E1", updated_at=at(1))
    put(client, user_h, diary, encrypted="PHONE", updated_at=at(2))
    put(client, user_h, diary, encrypted="LATE", updated_at=at(-60))
    assert held(diary)[2] == "PHONE" and set(versions()) == {"E1", "LATE"}
    d = put(client, user_h, diary, title="Diary", content="open", updated_at=at(3)).get_json()
    assert d["encrypted"] is None and d["content"] == "open" and "PHONE" in versions()


def test_edits_that_come_too_late_do_not_fill_the_history(app, client, user_h, diary):
    app.config["MAX_VERSIONS_PER_NOTE"] = 4
    lock(client, user_h, diary)
    for i in range(8):
        put(client, user_h, diary, encrypted=f"LATE {i}", updated_at=at(-60))
    assert len(client.get(f"/api/notes/{diary}/versions", headers=user_h).get_json()["versions"]) == 4


def test_locking_leaves_no_readable_copy(app, client, user_h, diary, held):
    def left(model):
        with app.app_context():
            return model.query.filter_by(note_id=diary).count()
    client.post(f"/api/notes/{diary}/live", headers=user_h, json={"client": uuid.uuid4().hex, "since": None})
    assert left(NoteLiveDoc) == 1
    lock(client, user_h, diary)
    assert left(NoteLiveDoc) == 0 and diary not in live.doc_cache.items
    client.delete(f"/api/notes/{diary}/permanent?trashed=1", headers=user_h)
    assert held(diary) == ("", "", None, False) and left(NoteVersion) == 0


def lock_me(client, h, new, **more):
    return client.put("/api/auth/me", headers=h, json={"lock": new, **more})


def test_a_second_device_cant_replace_the_key(client, user_h):
    assert lock_me(client, user_h, LOCK, replaces=None).status_code == 200
    other = {**LOCK, "salt": "z", "kid": "two"}
    for body in ({"replaces": None}, {}):  # {}: an earlier version of the web app
        r = lock_me(client, user_h, other, **body)
        assert r.status_code == 409 and r.get_json()["code"] == "lock_changed" and r.get_json()["lock"] == LOCK
    changed = {**LOCK, "salt": "new pin"}
    assert lock_me(client, user_h, changed, replaces=LOCK, same_key=True).get_json()["lock"] == changed
    assert client.get("/api/auth/me", headers=user_h).get_json()["old_locks"] == []


def test_a_name_sent_along_with_a_lock_is_kept(client, user_h):
    assert lock_me(client, user_h, LOCK, replaces=None, display_name="New").get_json()["display_name"] == "New"


def test_a_change_of_the_lock_that_is_sent_twice(client, user_h):
    """The first answer never came, so the app asks again."""
    changed = {**LOCK, "salt": "new pin"}
    for _ in range(2):
        assert lock_me(client, user_h, LOCK, replaces=None).status_code == 200
    for _ in range(2):
        assert lock_me(client, user_h, changed, replaces=LOCK, same_key=True).get_json()["lock"] == changed
    for _ in range(2):
        assert lock_me(client, user_h, None, replaces=changed).get_json()["old_locks"] == [changed]


def test_a_key_gets_its_name(client, user_h):
    unnamed = {k: v for k, v in LOCK.items() if k != "kid"}
    lock_me(client, user_h, unnamed, replaces=None)
    assert lock_me(client, user_h, LOCK, replaces=unnamed, same_key=True).get_json()["lock"] == LOCK
    # Another device hasn't heard of the name yet: it still is the same lock.
    changed = {**LOCK, "salt": "new pin"}
    assert lock_me(client, user_h, changed, replaces=unnamed, same_key=True).get_json()["lock"] == changed


def test_old_locks_and_encrypted_versions_are_nobody_elses(client, user_h, diary):
    lock_me(client, user_h, LOCK, replaces=None)
    lock_me(client, user_h, None, replaces=LOCK)
    lock(client, user_h, diary)
    put(client, user_h, diary, encrypted="E2", base_encrypted=text_hash("E1"))
    client.post("/api/auth/register", json={"username": "nosy", "password": "password123"})
    token = client.post("/api/auth/login", json={"username": "nosy", "password": "password123"}).get_json()["token"]
    nosy = {"Authorization": f"Bearer {token}"}
    (v,) = client.get(f"/api/notes/{diary}/versions", headers=user_h).get_json()["versions"]
    for path in (f"notes/{diary}", f"notes/{diary}/versions", f"notes/{diary}/versions/{v['id']}"):
        assert client.get(f"/api/{path}", headers=nosy).status_code == 404
    assert client.get("/api/auth/me", headers=nosy).get_json()["old_locks"] == []


def test_a_lock_from_before_encryption_can_be_upgraded(app, client, user_h):
    with app.app_context():
        User.query.filter(User.lock_json.is_(None)).update({"lock_json": json.dumps({"hash": "h", "salt": "s"})})
        db.session.commit()
    assert lock_me(client, user_h, LOCK).status_code == 200


def test_the_lock_stays_while_notes_need_it(client, user_h, diary):
    lock_me(client, user_h, LOCK, replaces=None)
    lock(client, user_h, diary)
    r = lock_me(client, user_h, None, replaces=LOCK)
    assert r.status_code == 409 and r.get_json()["code"] == "locked_notes" and r.get_json()["count"] == 1
    client.delete(f"/api/notes/{diary}", headers=user_h)
    assert lock_me(client, user_h, None).status_code == 409  # in Trash, it can still be restored
    put(client, user_h, diary, title="Diary", content="open", base_encrypted=text_hash("E1"), updated_at=at(5))
    me = lock_me(client, user_h, None, replaces=LOCK).get_json()
    assert me["lock"] is None and me["old_locks"] == [LOCK]  # for a note another device locked meanwhile
    assert lock_me(client, user_h, {**LOCK, "kid": "two"}, replaces=None).get_json()["old_locks"] == [LOCK]
