import json
import logging
import time

from flask import Blueprint, current_app, jsonify, request

from .extensions import db
from .models import Note, PushSubscription, utcnow
from .utils import APIError, login_required

bp = Blueprint("push", __name__, url_prefix="/api/push")
log = logging.getLogger(__name__)


def push_enabled():
    return bool(current_app.config.get("VAPID_PRIVATE_KEY") and current_app.config.get("VAPID_PUBLIC_KEY"))


@bp.get("/vapid-public-key")
def vapid_public_key():
    key = current_app.config.get("VAPID_PUBLIC_KEY") or None
    return jsonify({"key": key, "public_key": key, "enabled": push_enabled()})


@bp.post("/subscribe")
@login_required
def subscribe(user):
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") if isinstance(data.get("subscription"), dict) else data
    endpoint = sub.get("endpoint")
    keys = sub.get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        raise APIError("Invalid push subscription")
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
    for note in due:
        if push_enabled():
            send_to_user(note.user_id, reminder_payload(note))
        note.reminder_sent_at = now
        note.synced_at = now
    if due:
        db.session.commit()
    return len(due)


def run_worker():
    """Background loop: send due reminders and purge expired trash."""
    from .backups import maybe_run_backups
    from .notes import purge_expired_trash
    from .ocr import process_pending_ocr

    interval = current_app.config["REMINDER_POLL_SECONDS"]
    last_purge = 0
    log.info("Reminder worker started (every %ss, push %s)", interval, "on" if push_enabled() else "off")
    while True:
        try:
            n = send_due_reminders()
            if n:
                log.info("Sent %d reminder(s)", n)
            if time.time() - last_purge > 3600:
                purge_expired_trash()
                last_purge = time.time()
            if current_app.config["OCR_ENABLED"]:
                process_pending_ocr()
            maybe_run_backups()
        except Exception:  # noqa: BLE001
            log.exception("Worker iteration failed")
            db.session.rollback()
        finally:
            db.session.remove()
        time.sleep(interval)
