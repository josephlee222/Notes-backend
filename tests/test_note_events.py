"""The hook that hears every note change (app/note_events.py), whichever way the note is changed."""
import uuid

import pytest

from app import note_events
from app.extensions import db
from app.models import Note, User

from .conftest import login
from .test_live import Ed


@pytest.fixture
def heard(monkeypatch):
    out = []
    monkeypatch.setattr(note_events, "_after", [lambda changes: out.append([(c.kind, c.user_id) for c in changes])])
    return out


@pytest.fixture
def note(client, user_h, heard):
    r = client.post("/api/notes", headers=user_h, json={"title": "A", "content": "text"})
    assert heard == [[("created", None)]]
    heard.clear()
    return r.get_json()


def test_edits_trash_restore_and_purge(client, user_h, note, heard):
    url = f"/api/notes/{note['id']}"
    client.patch(url, headers=user_h, json={"content": "more"})
    client.patch(url, headers=user_h, json={"pinned": True, "tags": ["x"]})
    client.patch(url, headers=user_h, json={"content": "more"})  # nothing changed
    client.get(url, headers=user_h)
    assert heard == [[("updated", None)], [("updated", None)]]
    heard.clear()
    client.delete(url, headers=user_h)
    client.delete(url, headers=user_h)
    client.put(url, headers=user_h, json={"deleted": False})
    client.delete(url, headers=user_h)
    client.delete(f"{url}/permanent", headers=user_h)  # already gone for everyone
    assert heard == [[("deleted", None)], [("created", None)], [("deleted", None)]]


def test_sharing_and_a_collaborators_own_side(client, app, user_h, note, heard):
    r = client.post("/api/auth/register", json={"username": "bob", "password": "secret1"})
    bob_h, bob = {"Authorization": f"Bearer {r.get_json()['token']}"}, r.get_json()["user"]["id"]
    url = f"/api/notes/{note['id']}"
    client.post(f"{url}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    client.patch(f"{url}/mine", headers=bob_h, json={"tags": ["bob's"]})
    client.patch(url, headers=bob_h, json={"content": "from bob"})
    client.delete(f"{url}/collaborators/{bob}", headers=user_h)
    assert heard == [[("created", bob)], [("updated", bob)], [("updated", None)], [("deleted", bob)]]


def test_live_editing(client, user_h, note, heard):
    e = Ed(client, user_h, note["id"])
    e.poll()
    e.type(4, " typed")
    e.poll()
    e.poll()
    assert heard == [[("updated", None)]]


def test_one_change_per_note_and_commit_and_nothing_after_a_rollback(app, user_h, heard):
    with app.app_context():
        alice = User.query.filter_by(username="alice").one()
        n = Note(id=str(uuid.uuid4()), user_id=alice.id, title="x")
        db.session.add(n)
        db.session.flush()
        n.title = "y"
        db.session.commit()
        assert heard == [[("created", None)]]
        heard.clear()
        n.title = "z"
        db.session.flush()
        db.session.rollback()
        db.session.commit()
        assert heard == []


def test_a_failing_listener_never_stops_the_edit(client, user_h, note, heard, monkeypatch):
    def broken(session, changes):
        raise RuntimeError("no")
    monkeypatch.setattr(note_events, "_before", [broken])
    r = client.patch(f"/api/notes/{note['id']}", headers=user_h, json={"title": "B"})
    assert r.status_code == 200 and heard == [[("updated", None)]]
    assert client.get(f"/api/notes/{note['id']}", headers=user_h).get_json()["title"] == "B"


def test_admin_deleting_a_person(client, app, admin_h, user_h, note, heard):
    with app.app_context():
        uid = User.query.filter_by(username="alice").one().id
    assert login(client, "admin", "adminpass")
    assert client.delete(f"/api/admin/users/{uid}", headers=admin_h).status_code in (200, 204)
