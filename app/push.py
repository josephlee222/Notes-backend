import json
import logging
import time

from flask import Blueprint, current_app, jsonify, request

from . import safe_http
from .extensions import db
from .models import Note, NoteCollaborator, PushSubscription, utcnow
from .modules import enabled as modules_enabled, requires_module
from .utils import APIError, login_required

bp = Blueprint("push", __name__, url_prefix="/api/push")
log = logging.getLogger(__name__)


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
    keys = sub.get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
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
@bp.delete("/subscribe")
@login_required
def unsubscribe(user):
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint") or (data.get("subscription") or {}).get("endpoint")
    if not endpoint:
        raise APIError("endpoint is required")
    PushSubscription.query.filter_by(endpoint=endpoint, user_id=user.id).delete()
    db.session.commit()
    return jsonify({"ok": True})


@bp.post("/test")
@login_required
@requires_module("reminders")
def test_push(user):
    if not push_enabled():
        raise APIError("Push notifications are not configured on the server", 503)
    sent = send_to_user(user.id, {
        "title": "Test notification", "body": "Push notifications are working.",
        "url": "/", "tag": "test",
    })
    db.session.commit()
    return jsonify({"sent": sent})


def send_to_user(user_id, payload):
    from pywebpush import WebPushException, webpush

    sent = 0
    for sub in PushSubscription.query.filter_by(user_id=user_id).all():
        try:
            webpush(
                subscription_info=sub.info(),
                data=json.dumps(payload),
                vapid_private_key=current_app.config["VAPID_PRIVATE_KEY"],
                vapid_claims={"sub": current_app.config["VAPID_SUBJECT"]},
                ttl=3600,
            )
            sent += 1
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):
                db.session.delete(sub)
            else:
                log.warning("Push to subscription %s failed: %s", sub.id, e)
        except Exception as e:  # noqa: BLE001
            log.warning("Push to subscription %s failed: %s", sub.id, e)
    return sent


def reminder_payload(note):
    title = note.title or "Note reminder"
    body = (note.content or "").strip().splitlines()[0][:140] if (note.content or "").strip() else "Reminder"
    return {"title": title, "body": body, "note_id": note.id, "url": f"/note/{note.id}", "tag": f"reminder-{note.id}"}


def send_due_reminders(now=None):
    now = now or utcnow()
    due = Note.query.filter(
        Note.reminder_at.isnot(None), Note.reminder_at <= now, Note.reminder_sent_at.is_(None),
        Note.deleted_at.is_(None),
    ).all()
    wants = {}  # user id -> Reminders module on (a reminder that falls due while it is off is skipped, not saved up)

    def on(user):
        if user.id not in wants:
            wants[user.id] = modules_enabled(user, "reminders")
        return wants[user.id]

    for note in due:
        if push_enabled() and on(note.user):
            send_to_user(note.user_id, reminder_payload(note))
        note.reminder_sent_at = now
        note.synced_at = now
    # Collaborators' own reminders on notes shared with them.
    mine = NoteCollaborator.query.join(Note, Note.id == NoteCollaborator.note_id).filter(
        NoteCollaborator.reminder_at.isnot(None), NoteCollaborator.reminder_at <= now,
        NoteCollaborator.reminder_sent_at.is_(None), Note.deleted_at.is_(None), Note.purged.is_(False),
    ).all()
    for c in mine:
        if push_enabled() and on(c.user):
            send_to_user(c.user_id, reminder_payload(c.note))
        c.reminder_sent_at = now
        c.settings_at = now
    if due or mine:
        db.session.commit()
    return len(due) + len(mine)
