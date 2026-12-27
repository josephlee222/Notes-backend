import base64
import threading
import time
import uuid
from datetime import timedelta

import pytest
from pycrdt import Doc, Text

from app.extensions import db
from app.live import COMPACT_AFTER, MAX_UPDATE_BYTES
from app.models import NoteLiveUpdate, iso, utcnow


def _reg(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


class Ed:
    """A minimal live-editing client, like the web app's."""

    def __init__(self, client, h, note_id):
        self.c, self.h, self.nid = client, h, note_id
        self.id = uuid.uuid4().hex
        self.doc = Doc()
        self.since = None
        self.session = None
        self.pending = []

    @property
    def text(self):
        return str(self.doc.get("content", type=Text))

    def type(self, at, s):
        sv = self.doc.get_state()
        self.doc.get("content", type=Text).insert(len(self.text[:at].encode()), s)
        self.pending.append(base64.b64encode(self.doc.get_update(sv)).decode())

    def poll(self, status=200, **extra):
        body = {"client": self.id, "since": self.since, "session": self.session, "updates": self.pending, **extra}
        r = self.c.post(f"/api/notes/{self.nid}/live", headers=self.h, json=body)
        assert r.status_code == status, r.get_json()
        if status != 200:
            return r.get_json()
        j = r.get_json()
        self.pending = []
        if j.get("state"):
            if j["reset"] or self.session != j["session"]:
                self.doc = Doc()
            self.doc.apply_update(base64.b64decode(j["state"]))
        for u in j["updates"]:
            self.doc.apply_update(base64.b64decode(u))
        self.since, self.session = j["since"], j["session"]
        return j


def _note(client, h, content="hello"):
    nid = str(uuid.uuid4())
    assert client.put(f"/api/notes/{nid}", headers=h, json={"title": "T", "content": content}).status_code == 201
    return nid


def test_two_editors_merge_and_note_is_saved(client, user_h):
    bob_h = _reg(client, "bob")
    nid = _note(client, user_h)
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    a, b = Ed(client, user_h, nid), Ed(client, bob_h, nid)
    a.poll()
    b.poll()
    assert a.text == b.text == "hello"
    a.type(5, " world")
    b.type(0, ">> ")
    a.poll(cursor={"anchor": "AAA", "head": "AAA"})
    j = b.poll()
    a.poll()
    assert a.text == b.text == ">> hello world"
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == ">> hello world"
    peers = j["peers"]
    assert [p["username"] for p in peers] == ["alice"] and peers[0]["cursor"]["anchor"] == "AAA" and peers[0]["color"]


def test_outside_edit_is_folded_in(client, user_h):
    nid = _note(client, user_h, "one two three")
    a = Ed(client, user_h, nid)
    a.poll()
    a.type(0, "zero ")
    a.poll()
    # Another device (or an AI app) changes the end of the note while a's next edit is in flight.
    client.patch(f"/api/notes/{nid}", headers=user_h, json={"content": "zero one two three four"})
    a.type(len("zero one"), ",")
    a.poll()
    assert a.text == "zero one, two three four"
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == "zero one, two three four"


def test_view_only_and_locked(client, user_h):
    carol_h = _reg(client, "carol")
    nid = _note(client, user_h)
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "carol", "permission": "view"})
    c = Ed(client, carol_h, nid)
    c.poll()
    c.type(0, "x")
    assert c.poll(403)["error"]
    assert Ed(client, _reg(client, "dave"), nid).poll(404)
    client.patch(f"/api/notes/{nid}", headers=user_h, json={"locked": True})
    assert Ed(client, user_h, nid).poll(409)


def test_compaction_and_late_joiner(client, user_h, app):
    nid = _note(client, user_h, "")
    a = Ed(client, user_h, nid)
    a.poll()
    for i in range(COMPACT_AFTER + 5):
        a.type(len(a.text), "x")
        a.poll()
    with app.app_context():
        assert db.session.query(NoteLiveUpdate).filter_by(note_id=nid).count() <= COMPACT_AFTER
    b = Ed(client, user_h, nid)
    b.poll()
    assert b.text == "x" * (COMPACT_AFTER + 5)
    stale = Ed(client, user_h, nid)
    stale.session, stale.since = "old", 1
    j = stale.poll()
    assert j["reset"] and stale.text == b.text


def test_long_paste_is_one_update(client, user_h):
    a, b = (Ed(client, user_h, nid) for nid in [_note(client, user_h)] * 2)
    a.poll()
    b.poll()
    long = "a line of a long log\n" * 45_000  # about 0.9 MB
    a.type(5, long)
    a.poll()
    b.poll()
    assert b.text == "hello" + long
    assert client.get(f"/api/notes/{a.nid}", headers=user_h).get_json()["content"] == b.text
    a.type(0, "x" * MAX_UPDATE_BYTES)
    assert "2 MB" in a.poll(status=400)["error"]


def test_bad_update_rejected(client, user_h):
    nid = _note(client, user_h)
    a = Ed(client, user_h, nid)
    a.poll()
    a.pending = [base64.b64encode(b"\xff\xff\xff\xff garbage").decode()]
    a.poll(400)
    a.pending = []
    assert a.poll()["since"] >= 0
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == "hello"


def test_file_attachments(client, user_h):
    import io
    pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    r = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(pdf), "Report Q4.pdf")})
    assert r.status_code == 415  # images/audio only without kind=file
    r = client.post("/api/uploads?kind=file", headers=user_h, data={"file": (io.BytesIO(pdf), "Report Q4.pdf")})
    assert r.status_code == 201, r.get_json()
    j = r.get_json()
    assert j["kind"] == "file" and j["mime_type"] == "application/pdf" and j["filename"].endswith(".pdf")
    assert j["original_name"] == "Report Q4.pdf" and j["thumb_url"] is None
    path = "/uploads/" + j["filename"]
    r = client.get(path)
    assert r.status_code == 200 and r.mimetype == "application/pdf" and "attachment" not in r.headers.get("Content-Disposition", "")
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    r = client.get(path + "?download=1")
    assert "attachment" in r.headers["Content-Disposition"] and "Report%20Q4.pdf" in r.headers["Content-Disposition"]

    r = client.post("/api/uploads?kind=file", headers=user_h, data={"file": (io.BytesIO(b"<script>alert(1)</script>"), "x.html")})
    j = r.get_json()
    assert r.status_code == 201 and j["filename"].endswith(".bin")
    r = client.get("/uploads/" + j["filename"])
    assert r.mimetype == "application/octet-stream" and r.headers["Content-Disposition"].startswith("attachment")
    assert r.headers["Content-Security-Policy"] == "sandbox"

    r = client.post("/api/uploads?kind=file", headers=user_h, data={"file": (io.BytesIO(b"a,b\n1,2\n"), "data.csv")})
    assert r.get_json()["filename"].endswith(".csv") and r.get_json()["mime_type"] == "text/csv"
    assert len(client.get("/api/uploads", headers=user_h).get_json()["images"]) == 3


def test_offline_edit_with_base_is_merged_not_lost(client, user_h):
    bob_h = _reg(client, "bob")
    nid = _note(client, user_h, "Team handbook\nIntro\nRules\nEnd")
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    a = Ed(client, user_h, nid)
    a.poll()
    a.type(0, "ADMIN TOP\n")
    a.poll()
    # Bob edited offline earlier (older timestamp) from the original text, and now syncs it.
    r = client.put(f"/api/notes/{nid}", headers=bob_h, json={
        "content": "Team handbook\nIntro\nRules\nEnd [bob offline edit]", "base_content": "Team handbook\nIntro\nRules\nEnd",
        "updated_at": "2020-01-01T00:00:00Z"})
    assert r.get_json()["content"] == "ADMIN TOP\nTeam handbook\nIntro\nRules\nEnd [bob offline edit]"
    a.poll()
    assert a.text == "ADMIN TOP\nTeam handbook\nIntro\nRules\nEnd [bob offline edit]"
    # A client without a base still gets last-write-wins, as before.
    r = client.put(f"/api/notes/{nid}", headers=bob_h, json={"content": "replaced"})
    assert r.get_json()["content"] == "replaced"


def test_owner_settings_count_while_people_type(client, user_h):
    """Every letter makes the note newer. What the owner set a moment before (the app sends it a second or two later)
    isn't older than that."""
    def put(h, seconds, status=200, **fields):
        body = {"tags": [], "pinned": False, "deleted": False, "locked": False, "encrypted": None,
                "updated_at": iso(utcnow() - timedelta(seconds=seconds)), **fields}
        r = client.put(f"/api/notes/{nid}", headers=h, json=body)
        assert r.status_code == status, r.get_json()
        return r.get_json()

    bob_h = _reg(client, "bob")
    nid = _note(client, user_h)
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    b = Ed(client, bob_h, nid)
    b.poll()
    b.type(5, " from bob")
    b.poll()
    n = put(user_h, 2, tags=["trip"], pinned=True)
    assert (n["tags"], n["pinned"], n["content"]) == (["trip"], True, "hello from bob")
    b.type(0, "x")
    b.poll()
    assert put(user_h, 3600, tags=["old"])["tags"] == ["trip"]  # set long ago on a device that was offline
    assert not put(bob_h, 2, locked=True)["locked"]  # not the owner
    assert put(user_h, 2, deleted=True)["deleted"]
    assert b.poll(409)["error"]
    client.put(f"/api/notes/{nid}", headers=user_h, json={"deleted": False})

    b = Ed(client, bob_h, nid)
    b.poll()
    b.type(0, "y")
    b.poll()
    lock = {"title": "", "content": "", "locked": True, "encrypted": "secret", "base_title": "T"}
    n = put(user_h, 2, 409, **lock, base_content="xhello from bob")["note"]  # without bob's last letter
    n = put(user_h, 2, **lock, base_content=n["content"])
    assert (n["locked"], n["encrypted"], n["title"], n["content"]) == (True, "secret", "", "")
    b.type(0, "z")
    assert b.poll(404)["error"]
    # Without anyone typing, the newest edit still wins.
    nid = _note(client, user_h)
    assert put(user_h, 2, tags=["trip"])["tags"] == []


def test_one_version_per_live_session(client, user_h):
    bob_h = _reg(client, "bob")
    nid = _note(client, user_h, "start")
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    a, b = Ed(client, user_h, nid), Ed(client, bob_h, nid)
    a.poll()
    b.poll()
    for i in range(3):
        a.type(len(a.text), " a")
        a.poll()
        b.type(0, "b ")
        b.poll()
    vs = client.get(f"/api/notes/{nid}/versions", headers=user_h).get_json()["versions"]
    assert len(vs) == 1 and vs[0]["content"] == "start" and vs[0]["source"] == "Live: alice, bob"


@pytest.mark.parametrize("during", ["_session_doc", "_clean_cursor"])
def test_two_people_typing_at_the_same_moment(client, user_h, monkeypatch, during):
    """What one saves while the other's request has begun is neither undone nor missing from the note."""
    from app import live

    bob_h = _reg(client, "bob")
    nid = _note(client, user_h)
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    a, b = Ed(client, user_h, nid), Ed(client, bob_h, nid)
    a.poll()
    b.poll()
    a.type(5, " world")
    b.type(0, ">> ")
    original = getattr(live, during)

    def meanwhile(*args, **kw):
        monkeypatch.setattr(live, during, original)
        others.start()  # waits for b's request, which has read the note, or the note and its live document
        time.sleep(0.2)
        return original(*args, **kw)

    others = threading.Thread(target=a.poll)
    monkeypatch.setattr(live, during, meanwhile)
    b.poll()
    others.join()
    assert client.get(f"/api/notes/{nid}", headers=user_h).get_json()["content"] == ">> hello world"
    a.poll()
    b.poll()
    assert a.text == b.text == ">> hello world"
