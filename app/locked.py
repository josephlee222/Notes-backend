"""Locked notes and the lock (PIN or passphrase) that opens them.

A locked note is encrypted on the device: the server has its ciphertext (note.encrypted) and no text, so it can't merge
two edits of one as it does with other notes. What it can do is refuse an edit that wasn't made from what it holds now
(409 note_conflict, with the note as it is): the device has the key, merges the two and sends the result.

A client names what its edit was made from:
  base_encrypted               the hash (text_hash) of the ciphertext it had from the server
  base_title / base_content    the text, when the note wasn't locked yet
Versions of the web app from before this send no base for a locked note. Theirs are taken as they come, and what they
replace is kept as an encrypted version.

The lock (user.lock_json) is the only way to the key all of an account's locked notes are encrypted with, so it is never
replaced or removed by a device that doesn't know the current one.
"""
import hashlib
import json

from .extensions import db, write_lock
from .models import Note
from .utils import APIError

OLD_LOCKS = 5
TEXT = ("title", "content")


def text_hash(text):
    """How a client names a text (or ciphertext) it had or sent before."""
    return hashlib.sha256((text or "").encode("utf-8", "surrogatepass")).hexdigest()


def _refusal(message, code, **extra):
    e = APIError(message, 409)
    e.code, e.extra = code, extra
    return e


def _conflict(note):
    return _refusal("This note was locked or changed on another device", "note_conflict", note=note.to_dict())


def check_edit(note, data):
    """An owner's edit of a note that is locked, or that locks or unlocks it: (what of it to apply, made from what the
    note holds now?). When it was, it counts whatever the clocks say. Raises 409 when applying it would lose something."""
    new, base, base_text = data.get("encrypted"), data.get("base_encrypted"), data.get("base_content")
    if not (note.encrypted or new or isinstance(base, str)):
        return data, False
    sent = data.get("sent_hashes") if isinstance(data.get("sent_hashes"), list) else []
    text, was = (data.get("title") or "", data.get("content") or ""), (data.get("base_title") or "", base_text)
    if not note.encrypted:
        # About to be locked, or edited where it was still locked.
        held = (note.title, note.content)
        if text_hash(note.content) in sent or (held == text if isinstance(base, str) and not new else held == was):
            return data, True
        if isinstance(base, str) or isinstance(base_text, str):
            raise _conflict(note)
        return data, False
    now = text_hash(note.encrypted)
    if new == note.encrypted or now == base or now in sent:
        return data, True
    if isinstance(base, str):
        raise _conflict(note)
    if new or not any(k in data for k in (*TEXT, "encrypted")):
        return data, False
    if isinstance(base_text, str):
        # From a device that hasn't heard of the lock. Its settings are fine, its text can't go in.
        if text != was:
            raise _conflict(note)
        return {k: v for k, v in data.items() if k not in (*TEXT, "locked", "encrypted")}, False
    if "encrypted" in data:
        return data, False  # "Remove lock" in an earlier version of the web app
    raise _conflict(note)


def _loads(raw, default):
    try:
        return json.loads(raw) if raw else default
    except ValueError:
        return default


def lock_of(user):
    return _loads(user.lock_json, None)


def old_locks_of(user):
    """Locks that were removed. A device that was offline may still have a note locked with one."""
    return _loads(user.old_locks_json, [])


def set_lock(user, data):
    """PUT /auth/me {lock, replaces, same_key}: replaces is the lock this device knows (null: none), same_key says that
    the new one opens the same notes."""
    write_lock(user)
    new, now = data["lock"], lock_of(user)
    raw = json.dumps(new) if new is not None else None
    if raw and len(raw) > 4096:
        raise APIError("lock is too large")
    has_key = isinstance(now, dict) and bool(now.get("wrapped"))
    if data["replaces"] != now if "replaces" in data else (has_key and new is not None):
        raise _refusal("Your PIN was set or changed on another device. Reload the app and try again", "lock_changed",
                       lock=now, old_locks=old_locks_of(user))
    if has_key and new is None:
        left = Note.query.filter(Note.user_id == user.id, Note.encrypted.isnot(None), Note.purged.is_(False)).count()
        if left:
            raise _refusal("Some notes are still locked. Sync this device and try again", "locked_notes", count=left)
    if has_key and not (new is not None and data.get("same_key")):
        user.old_locks_json = json.dumps(([now] + old_locks_of(user))[:OLD_LOCKS])
    user.lock_json = raw


def locked_with_text():
    """How many locked notes also hold readable text: earlier versions of the app could leave some."""
    return db.session.query(Note.id).filter(
        Note.encrypted.isnot(None), Note.purged.is_(False), db.or_(Note.title != "", Note.content != "")).count()
