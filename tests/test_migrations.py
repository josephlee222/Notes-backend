"""Moving existing data to a new version: the migrations themselves, and what the version before still writes meanwhile."""
import json
import sqlite3

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app import create_app
from app.extensions import db
from app.models import Note, NoteCollaborator, iso
from app.notes import tidy_after_update
from app.search_index import ensure_search_index

from .test_labels import titles
from .test_social import _note, _reg

BEFORE = "e4a7c2f9d1b6"  # the version before notes.edited_at


@pytest.fixture
def old(tmp_path):
    """An app whose database is still the one of the version before, and a function that runs SQL there."""
    path = tmp_path / "old.db"
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}", "UPLOAD_FOLDER": str(tmp_path / "u")})

    def sql(statement, *values):
        con = sqlite3.connect(path)
        with con:
            rows = con.execute(statement, values).fetchall()
        con.close()
        return rows

    with app.app_context():
        upgrade(revision=BEFORE)
        sql("INSERT INTO users (id, username, password_hash, is_admin, is_active, created_at, updated_at) "
            "VALUES (1, 'u', 'x', 0, 1, '2026-01-01', '2026-01-01')")
        yield sql


def add_note(sql, note_id, **values):
    row = {"id": note_id, "user_id": 1, "title": "", "content": "", "pinned": 0, "purged": 0, "archived": 0, "locked": 0,
           "is_template": 0, "tags": "[]", **dict.fromkeys(("created_at", "updated_at", "synced_at"), "2026-01-01"), **values}
    sql(f"INSERT INTO notes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())


def interrupted(run, revision, step):
    """The disk is full, or the container is stopped, somewhere in the middle: at the statement that starts with step."""
    def stop(conn, cursor, statement, *_):
        if statement.strip().startswith(step):
            raise OSError("disk full")

    event.listen(Engine, "before_cursor_execute", stop)
    try:
        with pytest.raises(OSError):
            run(revision=revision)
    finally:
        event.remove(Engine, "before_cursor_execute", stop)


@pytest.mark.parametrize("step", ["UPDATE notes SET edited_at", "CREATE INDEX ix_notes_user_edited", "DROP TABLE notebooks"])
def test_an_interrupted_migration_runs_again(old, step):
    add_note(old, "a", tags='["\\u4ed5\\u4e8b"]')
    schema = "SELECT name, sql FROM sqlite_master ORDER BY name"
    before = old(schema)
    interrupted(upgrade, "core@head", step)
    assert old(schema) == before
    upgrade(revision="core@head")
    assert old("SELECT edited_at, tags FROM notes") == [("2026-01-01", '["仕事"]')]
    interrupted(downgrade, BEFORE, "ALTER TABLE notes DROP COLUMN edited_at")
    downgrade(revision=BEFORE)
    assert old("SELECT tags FROM notes") == [('["\\u4ed5\\u4e8b"]',)]


def test_going_back_over_reminders_that_repeat(old):
    """What the older version finds then: the next time of each, which rings once more, and nothing that repeats."""
    before, schema = "c8f2a5d9e3b7", "SELECT name, sql FROM sqlite_master ORDER BY name"
    upgrade(revision=before)
    add_note(old, "a", reminder_at="2027-01-04 01:00:00")
    was = old(schema)
    interrupted(upgrade, "core@head", "ALTER TABLE note_collaborators ADD COLUMN reminder_repeat")
    assert old(schema) == was
    upgrade(revision="core@head")
    assert old("SELECT reminder_at, reminder_repeat FROM notes") == [("2027-01-04 01:00:00", None)]
    rule = "FREQ=DAILY;DTSTART=20270104T010000;TZID=UTC"
    old("UPDATE notes SET reminder_repeat = ?", rule)
    interrupted(downgrade, before, "ALTER TABLE note_collaborators DROP COLUMN reminder_repeat")
    assert old("SELECT reminder_repeat FROM notes") == [(rule,)]
    downgrade(revision=before)
    assert old("SELECT reminder_at, reminder_sent_at FROM notes") == [("2027-01-04 01:00:00", None)]
    upgrade(revision="core@head")
    assert old("SELECT reminder_at, reminder_repeat FROM notes") == [("2027-01-04 01:00:00", None)]


def test_notes_deleted_forever_long_ago_keep_nothing(old):
    left = {"encrypted": '{"ct": "SECRET"}', "ocr_text": "SECRET", "image_sizes": "{}", "created_by_app": "Claude",
            "reminder_sent_at": "2026-01-01"}
    add_note(old, "gone", purged=1, deleted_at="2026-01-01", **left)
    add_note(old, "locked", encrypted='{"ct": "still wanted"}')
    for note in ("gone", "locked"):
        old("INSERT INTO note_versions (note_id, title, content, created_at, encrypted) VALUES (?, '', '', '2026-01-01', 'x')", note)
        old("INSERT INTO note_comments (note_id, user_id, body, resolved, created_at, updated_at) "
            "VALUES (?, 1, 'text', 0, '2026-01-01', '2026-01-01')", note)
    upgrade(revision="heads")
    assert old(f"SELECT {', '.join(left)} FROM notes WHERE id = 'gone'") == [(None,) * len(left)]
    assert old("SELECT encrypted FROM notes WHERE id = 'locked'") == [('{"ct": "still wanted"}',)]
    for table in ("note_versions", "note_comments"):
        assert old(f"SELECT note_id FROM {table}") == [("locked",)]


def test_published_templates_lose_the_labels_nobody_chose_to_publish(old):
    old("INSERT INTO template_listings (id, author_id, title, description, content, tags, category, installs, hidden, "
        "created_at, updated_at) VALUES ('t', 1, 'T', '', 'x', '[\"Divorce lawyer\"]', 'other', 0, 0, '2026-01-01', '2026-01-01')")
    add_note(old, "a", tags='["Divorce lawyer"]')
    upgrade(revision="heads")
    assert old("SELECT tags FROM template_listings") == [("[]",)]
    assert old("SELECT tags FROM notes") == [('["Divorce lawyer"]',)]


def test_what_the_old_version_writes_during_the_update_is_put_right(app, client, user_h):
    bob_h = _reg(client, "bob")
    first, last = _note(client, user_h, title="First"), _note(client, user_h, title="Last")
    client.post(f"/api/notes/{last['id']}/collaborators", headers=user_h, json={"username": "bob"})
    label = json.dumps(["仕事", "\ud83d half", "\\user"])
    with app.app_context():
        ensure_search_index()
        Note.query.filter_by(id=last["id"]).update({"edited_at": None, "tags_json": label})
        NoteCollaborator.query.update({"tags_json": label})
        db.session.commit()
        tidy_after_update()
        note = db.session.get(Note, last["id"])
        assert iso(note.edited_at) == iso(note.updated_at) == last["updated_at"]
        assert note.tags == ["仕事", "\ufffd half", "\\user"] == note.collaborators.one().tags
        assert iso(db.session.get(Note, first["id"]).edited_at) == first["edited_at"]
    for h in (user_h, bob_h):
        assert titles(client, h, q="仕事") == ["Last"]
    assert [n["title"] for n in client.get("/api/notes", headers=user_h).get_json()["notes"]] == ["Last", "First"]
