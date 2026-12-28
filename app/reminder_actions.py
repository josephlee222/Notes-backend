"""Snooze and Done on a reminder that rang, from its notification.

A push message carries a token (act) for the one time the reminder rang, and the buttons of the notification send it here:

    POST /api/reminders/act  {"token", "action": "snooze" | "done", "minutes": 60}

Nobody has to be signed in, so the web app's service worker can do it while the app is closed. The token is good for this
time of this person's reminder only, for three days, and until they sign out everywhere. Snooze moves the next ring and
keeps the rule of a reminder that repeats. Done clears one that doesn't; one that does has gone on to its next time by
itself (app/push.py). Both are changes like the person's own in the app, so their other devices hear of them the same way.
"""
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request
from itsdangerous import BadData, URLSafeTimedSerializer

from . import repeat
from .extensions import db, write_lock
from .models import Note, User, iso, utcnow
from .modules import require
from .notes import _touch, _went_on, apply_personal
from .social import _public_rate_limit
from .utils import APIError

bp = Blueprint("reminder_actions", __name__, url_prefix="/api/reminders")

# As long as a push service keeps the message (push.REMINDER_TTL), and a day to answer it.
GOOD_FOR = timedelta(days=3)
SNOOZE = range(5, 7 * 24 * 60 + 1)  # minutes


def millis(at):
    """A stored time the way the web app counts: it names an occurrence by it."""
    return (at - datetime(1970, 1, 1)) // timedelta(milliseconds=1)


def is_occurrence(mine, at):
    """Whether the reminder that rang at `at` (in milliseconds) is still the one that is set: untouched, or it repeats and
    only went on to a next time. Not when it was moved, snoozed or removed since. mine: see Note.settings_for()."""
    if mine.reminder_at is None:
        return False
    was = datetime(1970, 1, 1) + timedelta(milliseconds=at), mine.reminder_repeat
    return millis(mine.reminder_at) == at or _went_on(was, (mine.reminder_at, mine.reminder_repeat))


def _tokens():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="reminder-act")


def token_for(note, user, at):
    """What lets a device snooze or finish this reminder of the user's, which rings at `at`."""
    return _tokens().dumps([note.id, user.id, millis(at), user.token_version or 0])


def _refused(message, status, code):
    err = APIError(message, status)
    err.code = code
    return err


def _read(token):
    """(note id, user, occurrence) of a token that still counts."""
    old = _refused("This notification is too old. Open the note instead.", 401, "token_expired")
    try:
        note_id, user_id, at, version = _tokens().loads(token, max_age=GOOD_FOR.total_seconds())
    except (BadData, TypeError):
        raise old from None
    user = db.session.get(User, user_id)
    if user is None or version != (user.token_version or 0):
        raise old
    if not user.is_active:
        raise APIError("Account disabled", 403)
    require(user, "reminders")
    return note_id, user, at


@bp.post("/act")
def act():
    _public_rate_limit()
    data = request.get_json(silent=True) or {}
    action, minutes = data.get("action"), data.get("minutes", 60)
    if action not in ("snooze", "done"):
        raise APIError("action must be snooze or done")
    if action == "snooze" and (type(minutes) is not int or minutes not in SNOOZE):
        raise APIError(f"minutes must be a whole number from {SNOOZE[0]} to {SNOOZE[-1]}")
    note_id, user, at = _read(data.get("token"))
    write_lock()
    now = utcnow()
    note = db.session.get(Note, note_id)
    mine = note.settings_for(user) if note is not None else None
    if mine is None or note.purged or note.deleted_at is not None:
        raise APIError("Note not found", 404)
    if not is_occurrence(mine, at):
        raise _refused("This reminder was changed since it rang", 409, "reminder_moved")
    if action == "snooze":
        change = {"reminder_at": iso(now.replace(microsecond=0) + timedelta(minutes=minutes))}
    else:
        change = {} if repeat.parse(mine.reminder_repeat) else {"reminder_at": None}
    if apply_personal(mine, change, now) and mine is note:
        note.updated_at = now
        _touch(note, now)
    db.session.commit()
    return jsonify({"ok": True, "note_id": note.id, "reminder_at": iso(mine.reminder_at),
                    "reminder_repeat": mine.reminder_repeat})
