"""edited_at: when a note's title or text was last written in. What lists sort by and people see; organising a note
never moves it."""
import io
import uuid
import zipfile
from datetime import datetime, timedelta

import pytest

from app.extensions import db
from app.locked import text_hash
from app.models import Note, NoteVersion, User, iso, utcnow
from app.services import notes as svc

from .test_live import Ed, _reg

LONG_AGO = "2026-03-01T10:00:00Z"


def at(seconds=0):
    return iso(utcnow() + timedelta(seconds=seconds))


def make(client, h, title="T", content="text", when=LONG_AGO, **fields):
    r = client.put(f"/api/notes/{uuid.uuid4()}", headers=h, json={
        "title": title, "content": content, "created_at": when, "updated_at": when, **fields})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


@pytest.fixture()
def note(client, user_h):
    n = make(client, user_h)
    assert n["edited_at"] == LONG_AGO
    return n["id"]


@pytest.fixture()
def put(client, user_h, note):
    def send(status=200, **fields):
        r = client.put(f"/api/notes/{note}", headers=user_h, json=fields)
        assert r.status_code == status, r.get_json()
        return r.get_json()
    return send


def test_organising_leaves_it_alone(app, client, user_h, note, put):
    url = f"/api/notes/{note}"
    calls = [
        lambda: put(pinned=True, updated_at=at()),
        lambda: put(title="T", content="text", tags=["a"], updated_at=at(), base_title="T", base_content="text"),
        lambda: put(color="red", base_settings={"color": None}, edited_at=at()),
        lambda: client.patch(f"{url}/mine", headers=user_h, json={"reminder_at": "2030-01-01T00:00:00Z"}),
        lambda: client.post("/api/notes/settings", headers=user_h, json={"items": [{"id": note, "archived": True}]}),
        lambda: client.post("/api/notes/bulk", headers=user_h, json={"ids": [note], "action": "add_tags", "value": ["b"]}),
        lambda: client.post("/api/tags/rename", headers=user_h, json={"from": "b", "to": "c"}),
        lambda: client.delete("/api/tags/c", headers=user_h),
        lambda: client.post(f"{url}/share", headers=user_h),
        lambda: client.delete(url, headers=user_h),
        lambda: client.post(f"{url}/restore", headers=user_h),
        lambda: put(locked=True, updated_at=at()),
    ]
    for i, call in enumerate(calls):
        before = client.get(url, headers=user_h).get_json()
        r = call()
        assert not hasattr(r, "status_code") or r.status_code == 200, i
        n = client.get(url, headers=user_h).get_json()
        assert n["edited_at"] == LONG_AGO, i
        assert i == 8 or n["updated_at"] > before["updated_at"], i  # its version moves on all the same
    with app.app_context():
        user, n = User.query.filter_by(username="alice").one(), db.session.get(Note, note)
        svc.edit(user, n, {"tags": ["x"], "pinned": False}, source="Claude")
        svc.organise(user, [n], {"color": "blue"})
        svc.trash(user, n)
        svc.restore(user, n)
        assert iso(n.edited_at) == LONG_AGO


def test_writing_moves_it_by_the_devices_clock(put):
    typed = at(-300)
    assert put(content="two", edited_at=typed, updated_at=at())["edited_at"] == typed
    assert put(title="Other", edited_at=at(-600), updated_at=at())["edited_at"] == typed  # never back
    before = utcnow()
    assert iso(before) <= put(content="three", edited_at=at(9999), updated_at=at())["edited_at"] <= at()  # nor ahead
    put(content="four", edited_at="soon", status=400)


def test_an_earlier_web_app_that_does_not_send_it(put):
    typed = at(-300)
    assert put(content="two", updated_at=typed)["edited_at"] == typed
    put(pinned=True, updated_at=at())
    # Typed offline and merged in later: that is when it was typed, not when it arrived.
    n = put(content="two, three", base_title="T", base_content="two", updated_at=at(-200))
    assert n["content"] == "two, three" and at(-201) < n["edited_at"] < at(-199)
    assert at(-5) < put(content="now")["edited_at"] <= at()


def test_an_edit_that_ends_up_as_the_same_text(put):
    typed = at(-300)
    edit = {"content": "text\nmore", "base_title": "T", "base_content": "text", "updated_at": typed, "edited_at": typed}
    assert put(**edit)["edited_at"] == typed
    assert put(**{**edit, "updated_at": at(), "edited_at": at()})["edited_at"] == typed


def test_locking_is_not_writing(put):
    locked = {"title": "", "content": "", "locked": True}
    for sent in ({}, {"edited_at": LONG_AGO}):
        n = put(**locked, encrypted="E1", base_title="T", base_content="text", updated_at=at(), **sent)
        assert n["encrypted"] == "E1" and n["edited_at"] == LONG_AGO
        # A new PIN writes it anew; typing in it does as well, and only the device can tell.
        n = put(**locked, encrypted="E2", base_encrypted=text_hash("E1"), updated_at=at(), **sent)
        assert n["encrypted"] == "E2" and n["edited_at"] == LONG_AGO
        n = put(title="T", content="text", locked=False, encrypted=None, base_encrypted=text_hash("E2"), updated_at=at(), **sent)
        assert n["content"] == "text" and n["edited_at"] == LONG_AGO
    put(**locked, encrypted="E1", base_title="T", base_content="text", updated_at=at())
    typed = at(-1)
    assert put(**locked, encrypted="E3", base_encrypted=text_hash("E1"), updated_at=at(), edited_at=typed)["edited_at"] == typed


def test_edits_made_on_the_server(app, client, user_h, note):
    url = f"/api/notes/{note}"

    def moved():
        """Whether it was edited just now; then it was long ago again."""
        with app.app_context():
            n = db.session.get(Note, note)
            new = n.edited_at > utcnow() - timedelta(minutes=1)
            n.edited_at = datetime(2026, 3, 1, 10)
            db.session.commit()
            return new

    with app.app_context():
        svc.edit(User.query.filter_by(username="alice").one(), db.session.get(Note, note), {"content": "by an app"}, source="Claude")
    assert moved() and not moved()
    v = client.get(f"{url}/versions", headers=user_h).get_json()["versions"][0]["id"]
    assert client.post(f"{url}/versions/{v}/restore", headers=user_h).status_code == 200
    assert moved()
    ed = Ed(client, user_h, note)
    ed.poll()
    assert not moved()
    ed.type(0, "live ")
    ed.poll()
    assert moved()
    # An edit from outside is worked into the live document, and what both gives goes back into the note.
    ed.type(0, "x")
    client.put(url, headers=user_h, json={
        "content": "live text!", "base_title": "T", "base_content": "live text", "updated_at": at(-300)})
    ed.poll()
    assert client.get(url, headers=user_h).get_json()["content"] == "xlive text!" and moved()


def test_lists_go_by_it(app, client, user_h):
    old = make(client, user_h, "Same", "see [[Target]] #1\n- [ ] old task", "2026-01-01T00:00:00Z", tags=["Pub"])
    new = make(client, user_h, "same", "see [[Target]] #2\n- [ ] new task", "2026-02-01T00:00:00Z", tags=["Pub"])
    target = make(client, user_h, "Target", when="2025-12-01T00:00:00Z")
    make(client, user_h, "Tasks", when="2026-01-01T00:00:00Z")
    last = make(client, user_h, "Tasks", when="2026-02-01T00:00:00Z")
    link = make(client, user_h, "Links", "[[Same]]", when="2025-12-01T00:00:00Z")
    # Pinned and unpinned again: that is all that happened to the older ones since.
    for n in (old, *client.get("/api/notes?q=Tasks", headers=user_h).get_json()["notes"][1:]):
        for action in ("pin", "unpin"):
            client.post("/api/notes/bulk", headers=user_h, json={"ids": [n["id"]], "action": action})
    get = lambda path: client.get(path, headers=user_h).get_json()  # noqa: E731
    assert [n["id"] for n in get("/api/notes?q=see")["notes"]] == [new["id"], old["id"]]
    assert [n["id"] for n in get("/api/trash")["notes"]] == []
    back = get(f"/api/notes/{target['id']}/backlinks")["notes"]
    assert [(n["id"], n["edited_at"]) for n in back] == [(new["id"], new["edited_at"]), (old["id"], old["edited_at"])]
    assert get("/api/notes/resolve?title=SAME")["id"] == new["id"]
    graph = get("/api/graph")
    assert [n["updated_at"] for n in graph["nodes"] if n["id"] == old["id"]] == [old["edited_at"]]
    assert [e["target"] for e in graph["edges"] if e["source"] == link["id"]] == [new["id"]]
    # What was edited in January, not what was pinned today.
    assert [n["id"] for n in get("/api/calendar?from=2026-01-01T00:00:00Z&to=2026-01-02T00:00:00Z")["notes"]][:1] == [old["id"]]
    today = get(f"/api/calendar?from={at(-3600)}&to={at(3600)}")["notes"]
    assert today == []
    # What other people see.
    nb = client.post("/api/notebooks", headers=user_h, json={"label": "Pub"}).get_json()
    public = client.get(f"/api/public/u/alice/{nb['slug']}").get_json()["notes"]
    assert [(n["id"], n["updated_at"]) for n in public] == [(new["id"], new["edited_at"]), (old["id"], old["edited_at"])]
    page = client.get(f"/api/public/u/alice/{nb['slug']}/notes/{old['id']}").get_json()["note"]
    share = client.post(f"/api/notes/{old['id']}/share", headers=user_h).get_json()["share_id"]
    assert page["updated_at"] == client.get(f"/api/shared/{share}").get_json()["updated_at"] == old["edited_at"]
    with app.app_context():
        from app import tasks
        alice = User.query.filter_by(username="alice").one()
        assert [n.id for n in svc.search(alice, text="see")[0]] == [new["id"], old["id"]]
        assert {n.id for n in svc.search(alice, updated_after=datetime(2026, 1, 15))[0]} == {new["id"], last["id"]}
        assert [n.id for n, _ in tasks.collect(alice)] == [new["id"], old["id"]]
        assert tasks.tasks_note(alice).id == last["id"]


def test_export_and_import_keep_it(client, user_h):
    n = make(client, user_h, "Kept")
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"pinned": True})
    data = client.get("/api/export", headers=user_h).data
    md = zipfile.ZipFile(io.BytesIO(data)).read("notes/Kept.md").decode()
    assert f"edited_at: '{LONG_AGO}'" in md and "updated_at: '" in md
    bob_h = _reg(client, "bob")

    def imported(text, h=bob_h):
        r = client.post("/api/import", headers=h, data={"file": (io.BytesIO(text.encode()), "x.md")}, content_type="multipart/form-data")
        assert r.get_json() == {"imported": 1}
        return max(client.get("/api/notes", headers=h).get_json()["notes"], key=lambda n: n["updated_at"])

    got = imported(md)
    assert got["edited_at"] == LONG_AGO and got["updated_at"] > at(-60)
    older = "\n".join(line for line in md.split("\n") if not line.startswith("edited_at")).replace("Kept", "Older")
    line = next(x for x in older.split("\n") if x.startswith("updated_at"))
    assert imported(older.replace(line, "updated_at: 2026-04-01T10:00:00Z"))["edited_at"] == "2026-04-01T10:00:00Z"
    for odd in ("2999-01-01", "soon", "[1]"):
        assert at(-60) < imported(f"---\ntitle: odd\nedited_at: {odd}\n---\ntext")["edited_at"] <= at()


def test_modules_get_it_too(app, note):
    from app.modules.custom.rpc import note_view

    with app.test_request_context():
        n = db.session.get(Note, note)
        assert note_view(n.user, n, False)["edited_at"] == LONG_AGO
        assert NoteVersion.query.count() == 0
