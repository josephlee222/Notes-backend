"""One place that knows when notes change, whoever changes them (the API, sync, live editing, AI apps, an import).

SQLAlchemy tells it about every Note and NoteCollaborator written through the ORM, so no code path has to remember to
call it. A change is (note id, user id, kind, owner id): kind is "created", "updated" or "deleted"; user id is None
when it concerns everyone who can see the note, or one person when only their side changed (their own labels, pin or
colour, or the note being shared with them or taken away). Moving a note to the trash is "deleted" and taking it out
again "created". Several changes to a note in one transaction count as one.

Two kinds of listeners, run once per commit:
  before_commit(fn)  fn(session, changes) inside the transaction: what it writes is saved with the change, or not at all
  after_commit(fn)   fn(changes) once it is saved; no database work here (the session can't be used)
A listener that fails is logged and never stops the note from being saved.
"""
import logging
from collections import namedtuple

from sqlalchemy import event, inspect

from .extensions import db
from .models import Note, NoteCollaborator

log = logging.getLogger(__name__)

Change = namedtuple("Change", "note_id user_id kind owner_id")

# Note columns whose change people would notice (not sync times, search text or picture sizes).
NOTE_COLUMNS = ("title", "content", "tags_json", "color", "pinned", "archived", "reminder_at", "reminder_repeat",
                "is_template", "locked", "encrypted")
MINE_COLUMNS = ("tags_json", "color", "pinned", "archived", "reminder_at", "reminder_repeat", "permission")

_KEY = "note_changes"
_before, _after = [], []


def before_commit(fn):
    _before.append(fn)
    return fn


def after_commit(fn):
    _after.append(fn)
    return fn


def merge_kinds(old, new):
    """What two changes to a note amount to: created then updated is still created, deleted then back is updated."""
    if old == "created" and new == "updated":
        return "created"
    if old == "deleted" and new == "created":
        return "updated"
    return new


def _was(state, name):
    """A column's value before this flush."""
    h = state.attrs[name].history
    if h.has_changes():
        return h.deleted[0] if h.deleted else None
    return getattr(state.object, name)


def _changed(state, columns):
    return any(state.attrs[c].history.has_changes() for c in columns)


def _note_change(state, note):
    gone = note.deleted_at is not None or bool(note.purged)
    if not state.persistent:
        return None if gone else "created"
    was_gone = _was(state, "deleted_at") is not None or bool(_was(state, "purged"))
    if gone != was_gone:
        return "deleted" if gone else "created"
    return "updated" if not gone and _changed(state, NOTE_COLUMNS) else None


# After the flush: new rows have their ids by now, and SQLAlchemy still knows what each one was before.
@event.listens_for(db.session, "after_flush")
def _collect(session, _ctx):
    found = []
    for obj in session.new:
        if isinstance(obj, Note):
            found.append((obj.id, None, _note_change(inspect(obj), obj), obj.user_id))
        elif isinstance(obj, NoteCollaborator):
            found.append((obj.note_id, obj.user_id, "created", obj.user_id))
    for obj in session.dirty:
        if isinstance(obj, Note):
            found.append((obj.id, None, _note_change(inspect(obj), obj), obj.user_id))
        elif isinstance(obj, NoteCollaborator) and _changed(inspect(obj), MINE_COLUMNS):
            found.append((obj.note_id, obj.user_id, "updated", obj.user_id))
    for obj in session.deleted:
        if isinstance(obj, Note):
            found.append((obj.id, None, "deleted", obj.user_id))
        elif isinstance(obj, NoteCollaborator):
            found.append((obj.note_id, obj.user_id, "deleted", obj.user_id))
    for note_id, user_id, kind, owner_id in found:
        if kind is None:
            continue
        seen = session.info.setdefault(_KEY, {})
        old = seen.get((note_id, user_id))
        seen[note_id, user_id] = Change(note_id, user_id, merge_kinds(old.kind, kind) if old else kind, owner_id)


def _run(listeners, *args):
    for fn in listeners:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - a listener must never undo someone's edit
            log.exception("note change listener %s failed", getattr(fn, "__name__", fn))


@event.listens_for(db.session, "before_commit")
def _before_commit(session):
    if session.new or session.dirty or session.deleted:
        session.flush()
    changes = session.info.get(_KEY)
    if changes:
        _run(_before, session, list(changes.values()))


@event.listens_for(db.session, "after_commit")
def _after_commit(session):
    changes = session.info.pop(_KEY, None)
    if changes:
        _run(_after, list(changes.values()))


@event.listens_for(db.session, "after_rollback")
def _forget(session):
    session.info.pop(_KEY, None)
