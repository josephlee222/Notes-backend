"""Push notifications: the devices people registered for them, and the reminders sent to them.

The main worker calls send_due_reminders() every REMINDER_POLL_SECONDS. A reminder is marked as sent before it goes
out, or goes on to its next time when it repeats (app/repeat.py), so nobody gets it twice, and nothing in the database is
locked while a push service takes its time.
"""
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

from flask import Blueprint, current_app, jsonify, request

from . import repeat, safe_http
from .extensions import db
from .models import Note, NoteCollaborator, PushSubscription, User, iso, utcnow
from .modules import enabled as modules_enabled, requires_module
from .reminder_actions import is_occurrence, millis, token_for
from .services.plain import plain_lines
from .utils import APIError, login_required

bp = Blueprint("push", __name__, url_prefix="/api/push")
log = logging.getLogger(__name__)

# The most seconds one device's push service gets, from looking up its name to its answer.
TIMEOUT = 15
# How long the push services keep a message for a device that is off or has no signal (seconds).
REMINDER_TTL = 48 * 3600
# A reminder this late has its turn without ringing: its note was in the trash, or the server was off for long.
TOO_LATE = timedelta(days=1)
# Devices whose push service had a problem are tried again after these pauses, for about 2 hours in all.
RETRY_GAPS = [timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 40, 45)]


def push_enabled():
    return bool(current_app.config.get("VAPID_PRIVATE_KEY") and current_app.config.get("VAPID_PUBLIC_KEY"))


@bp.get("/vapid-public-key")
def vapid_public_key():
    key = current_app.config.get("VAPID_PUBLIC_KEY") or None
    return jsonify({"key": key, "public_key": key, "enabled": push_enabled()})


def _check_endpoint(endpoint):
    """Refuse a push address that would have this server send requests into its own network. Browsers' push services all
    have public https addresses."""
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        raise APIError("Invalid push subscription")
    if current_app.config["PUSH_ALLOW_PRIVATE"]:
        return
    try:
        safe_http.check_public(endpoint)
    except safe_http.Refused as e:
        raise APIError(f"Invalid push subscription: {e}")


@bp.post("/subscribe")
@login_required
@requires_module("reminders")
def subscribe(user):
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") if isinstance(data.get("subscription"), dict) else data
    endpoint = sub.get("endpoint")
    keys = sub.get("keys")
    if not endpoint or not isinstance(keys, dict) or not all(isinstance(keys.get(k), str) and keys[k] for k in ("p256dh", "auth")):
        raise APIError("Invalid push subscription")
    _check_endpoint(endpoint)
    existing = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if existing:
        existing.user_id = user.id
        existing.p256dh = keys["p256dh"]
        existing.auth = keys["auth"]
    else:
        db.session.add(PushSubscription(user_id=user.id, endpoint=endpoint, p256dh=keys["p256dh"], auth=keys["auth"]))
    db.session.commit()
    return jsonify({"ok": True}), 201


@bp.post("/unsubscribe")
@login_required
def unsubscribe(user):
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription")
    endpoint = data.get("endpoint") or (sub.get("endpoint") if isinstance(sub, dict) else None)
    if not endpoint or not isinstance(endpoint, str):
        raise APIError("endpoint is required")
    PushSubscription.query.filter_by(endpoint=endpoint, user_id=user.id).delete()
    db.session.commit()
    return jsonify({"ok": True})


def drop_subscriptions(user_id, keep=None):
    """Forget a person's devices, except the one whose endpoint is `keep`: a device that is signed out from afar
    must not go on showing reminders. The caller commits."""
    q = PushSubscription.query.filter(PushSubscription.user_id == user_id)
    if isinstance(keep, str):
        q = q.filter(PushSubscription.endpoint != keep)
    q.delete(synchronize_session=False)


class _SafePost:
    """What pywebpush sends with: only to public addresses, without following redirects, and over at the deadline."""
    @staticmethod
    def post(url, data, headers, timeout):
        answer = safe_http.post(url, data, dict(headers), timeout, current_app.config["PUSH_ALLOW_PRIVATE"])
        return SimpleNamespace(status_code=answer.status, reason="", text="", headers={})


def _post(sub_id, info, payload, ttl, topic):
    from pywebpush import WebPushException, webpush

    headers = {"Urgency": "high"}  # wakes a sleeping phone
    if topic:
        headers["Topic"] = topic  # replaces an earlier message with this topic that is still waiting
    try:
        webpush(
            subscription_info=info,
            data=json.dumps(payload, ensure_ascii=False),  # (日 is 3 bytes then, not 6: push services take 4 KB at most)
            vapid_private_key=current_app.config["VAPID_PRIVATE_KEY"],
            vapid_claims={"sub": current_app.config["VAPID_SUBJECT"]},
            ttl=ttl,
            timeout=TIMEOUT,
            requests_session=_SafePost,
            headers=headers,
        )
        return "sent"
    except WebPushException as e:
        status = getattr(e.response, "status_code", None) or 0
        if status in (404, 410):
            return "gone"
        log.warning("Push to subscription %s failed: %s", sub_id, e)
        return "later" if status == 429 or status >= 500 else "refused"
    except safe_http.Refused as e:  # no connection, or no answer in time
        log.warning("Push to subscription %s failed: %s", sub_id, type(e).__name__)
        return "later"
    except Exception as e:  # noqa: BLE001 - a broken subscription must not stop the others
        log.warning("Push to subscription %s failed: %s", sub_id, e)
        return "refused"


def send_to_user(user_id, payload, ttl, topic=None, only=None, skip=(), beat=None):
    """Send a message to a person's devices. Returns how many got it, and the endpoints worth another try.

    only: just these endpoints. skip: endpoints that didn't answer a moment ago; they count as failed without waiting
    for them again. beat: called before each device, so a slow one doesn't make the worker look stuck."""
    devices = [(s.id, s.info()) for s in PushSubscription.query.filter_by(user_id=user_id)
               if only is None or s.endpoint in only]
    db.session.commit()  # no transaction stays open while the push services answer
    sent, failed, gone = 0, set(), []
    for sub_id, info in devices:
        if beat:
            beat()
        result = "later" if info["endpoint"] in skip else _post(sub_id, info, payload, ttl, topic)
        if result == "sent":
            sent += 1
        elif result == "later":
            failed.add(info["endpoint"])
        elif result == "gone":
            gone.append(info["endpoint"])  # not the id: a new device may have been given it by now
    if gone:
        PushSubscription.query.filter(PushSubscription.endpoint.in_(gone)).delete(synchronize_session=False)
        db.session.commit()
    return sent, failed


# ---- what a reminder says ----------------------------------------------------

def first_words(content, title="", limit=140):
    """The first line of a note that says something its title doesn't, without Markdown signs."""
    said = (line for line in plain_lines(content, tables=False, numbers=True) if line != (title or "").strip())
    text = next(said, "")
    return text[:limit] + ("…" if len(text) > limit else "")


def reminder_payload(note, user, at):
    """What the user's devices get. `at`: the time it rings for, so the app and its service worker (public/push-sw.js in the
    web app) can tell whether they showed this reminder already, and the note which one it was opened from (?rang=).
    `act`: what Snooze and Done on the notification need (app/reminder_actions.py). `repeats`: it goes on by itself, so Done
    has nothing to do."""
    secret = note.locked or note.encrypted
    return {
        "title": "Locked note" if secret else note.title or "Note reminder",
        "body": ("" if secret else first_words(note.content, note.title)) or "Reminder",
        "note_id": note.id, "at": iso(at), "url": f"/note/{note.id}?rang={millis(at)}", "tag": f"reminder-{note.id}",
        "act": token_for(note, user, at), "repeats": repeat.parse(note.settings_for(user).reminder_repeat) is not None,
    }


# ---- sending the ones that are due -------------------------------------------

@dataclass
class _Reminder:
    note_id: str
    user_id: int
    at: datetime
    # Only for one that failed: the endpoints still waiting for it, how often it was tried again, and when it is next.
    devices: set | None = None
    tries: int = 0
    again_at: datetime | None = None


# Reminders some device didn't get because its push service had a problem. Kept in the worker's memory: a restart
# forgets them, which is better than ringing twice.
_waiting = []


def _claim(model, row_id, at, repeats, now):
    """Mark one reminder as sent, in a short transaction of its own, before it is sent. One that repeats goes on to its
    next time instead. False when another worker was first, or when it was changed in the meantime. This is what makes a
    second worker or a restart harmless."""
    stamp = utcnow()
    rule = repeat.parse(repeats)  # (none that can be read: then it rings this once)
    turn = {"reminder_at": repeat.next_time(rule, now)} if rule else {"reminder_sent_at": stamp}
    changed = {"synced_at": stamp} if model is Note else {"settings_at": stamp}  # so the person's devices learn of it
    n = model.query.filter(
        model.id == row_id, model.reminder_at == at, model.reminder_repeat == repeats, model.reminder_sent_at.is_(None),
    ).update({**turn, **changed}, synchronize_session=False)
    db.session.commit()
    return n == 1


def _payload_now(r):
    """The reminder's message as things are now, or None when it shouldn't ring any more: moved, snoozed, removed, the
    note thrown away or no longer shared, the account switched off, or its Reminders module off."""
    note, user = db.session.get(Note, r.note_id), db.session.get(User, r.user_id)
    mine = note.settings_for(user) if note is not None else None
    if (mine is None or note.deleted_at is not None or not is_occurrence(mine, millis(r.at)) or not user.is_active
            or not modules_enabled(user, "reminders")):
        return None
    return reminder_payload(note, user, r.at)


def _ring(r, now, silent, beat):
    """Send a reminder to the person's devices and keep it for later if some couldn't be reached. `silent` collects
    the endpoints that failed in this round, so several reminders for one device wait for it only once."""
    payload = _payload_now(r) if push_enabled() else None
    if payload is None:
        return
    _, failed = send_to_user(r.user_id, payload, ttl=REMINDER_TTL, topic=r.note_id.replace("-", ""), only=r.devices,
                             skip=silent, beat=beat)
    silent |= failed
    if failed and r.tries < len(RETRY_GAPS):
        r.devices, r.again_at = failed, now + RETRY_GAPS[r.tries]
        r.tries += 1
        _waiting.append(r)
    elif failed:
        log.warning("Gave up on a reminder for %d device(s) after %d tries", len(failed), r.tries + 1)


def send_due_reminders(now=None, beat=None):
    """Send every reminder that is due, then try the ones that failed before again. Returns how many fell due."""
    now = now or utcnow()

    def fell_due(mine):
        # In Trash nothing rings, but one that repeats goes on: once the note is back, only its times from then on count.
        return (mine.reminder_at <= now, mine.reminder_sent_at.is_(None), Note.purged.is_(False),
                db.or_(Note.deleted_at.is_(None), mine.reminder_repeat.isnot(None)))
    due = [(Note, *row) for row in db.session.query(
        Note.id, Note.id, Note.user_id, Note.reminder_at, Note.reminder_repeat).filter(*fell_due(Note))]
    # Collaborators' own reminders on notes shared with them.
    theirs = NoteCollaborator
    due += [(theirs, *row) for row in db.session.query(
        theirs.id, theirs.note_id, theirs.user_id, theirs.reminder_at, theirs.reminder_repeat)
        .join(Note, Note.id == theirs.note_id).filter(*fell_due(theirs))]
    db.session.commit()
    silent, count = set(), 0
    for model, row_id, note_id, user_id, at, repeats in due:
        if not _claim(model, row_id, at, repeats, now):
            continue
        count += 1
        rule = repeat.parse(repeats)
        if rule and now - at > TOO_LATE:  # after days without the server it rings for the last time there was
            later = repeat.next_time(rule, now - TOO_LATE)
            while later <= now:
                at, later = later, repeat.next_time(rule, later)
        if now - at <= TOO_LATE:
            _ring(_Reminder(note_id, user_id, at), now, silent, beat)
    for r in [r for r in _waiting if r.again_at <= now]:
        _waiting.remove(r)
        _ring(r, now, silent, beat)
    return count
