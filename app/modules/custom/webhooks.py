"""Webhooks: a custom module's own server hears when notes change, also while the app is closed.

module.json declares where and what, with the permission "webhooks":
  "webhook": {"url": "https://hooks.example.com/notes", "events": ["note.updated"], "include": "note"}
events defaults to all three (note.created, note.updated, note.deleted); include is "ids" (default) or "note", which
sends the note as notes.get returns it and also needs notes.read. Only for people who have the module on and agreed to
it, for this very host: see asks() in __init__.py.

A change is recorded in module_deliveries in the same transaction as the note (note_events.py), one row per person
and note, so typing gives one message once it pauses, not one per save. The "main" worker sends them from a thread of
its own (run), so a slow receiver never holds up reminders. What is sent is read at that moment, after checking the
person's consent and access again.

Messages follow the Standard Webhooks spec (standardwebhooks.com), so its libraries verify them: headers webhook-id
(the same when a message is tried again), webhook-timestamp and webhook-signature, "v1," + base64 of HMAC-SHA256 over
"<id>.<timestamp>.<body>" with the module's secret. Any 2xx answer counts as received; others are tried again after
RETRY_AFTER, then given up. 410 gives up at once.
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import case

from ... import note_events, safe_http
from ...extensions import db
from ...models import ModuleAudit, ModuleDelivery, ModuleGrant, ModuleHook, Note, NoteCollaborator, User, iso, utcnow

log = logging.getLogger(__name__)

EVENTS = ("note.created", "note.updated", "note.deleted")
# Seconds until a message that failed is tried again; after the last one it is given up (about 9 hours in all).
RETRY_AFTER = (30, 120, 600, 3600, 4 * 3600, 4 * 3600)
SECRET_PREFIX = "whsec_"
BATCH = 100
AT_ONCE = 4  # modules sent to at the same time
TURN = 10  # seconds after which a module with a slow receiver lets the others go on; what is left goes next time

# How sending went. final: don't try this message again. busy: the receiver has trouble, so let the rest wait too.
Sent = namedtuple("Sent", "ok why final busy")
# Something here went wrong with a message, which says nothing about the ones after it.
OURS = Sent(False, "This message couldn't be sent; the server's log says why", final=False, busy=False)


def host_of(url):
    return urlsplit(url).netloc


def new_secret():
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(24)).decode()


def sync_hook(module_id, manifest):
    """Match the module's hook to its active version (after an install or undo). The secret stays the same. No commit."""
    row = db.session.get(ModuleHook, module_id)
    wanted = bool(manifest.get("webhook"))
    if row is None:
        if wanted:
            db.session.add(ModuleHook(module_id=module_id, secret=new_secret()))
        return
    row.active = wanted
    if not wanted:
        ModuleDelivery.query.filter_by(module_id=module_id).delete()


def drop(module_id):
    """Forget the module's hook and what was still to send. No commit."""
    ModuleHook.query.filter_by(module_id=module_id).delete()
    ModuleDelivery.query.filter_by(module_id=module_id).delete()


# ---- Recording --------------------------------------------------------------------------------------------------------

def _targets(session):
    """{module id: (events, permission)} of the webhooks to feed; usually empty, after one tiny query."""
    ids = [mid for (mid,) in session.query(ModuleHook.module_id).filter(ModuleHook.active.is_(True))]
    if not ids:
        return {}
    from . import active_packages, hook_permission

    out = {}
    for mid, row in active_packages().items():
        hook = row.manifest.get("webhook") if mid in ids else None
        if hook:
            out[mid] = (hook["events"], hook_permission(hook))
    return out


def _agreed(session, module_id, permission, user_ids=None):
    """The people whose changes go to this module: on for them, and they agreed to this webhook."""
    from .. import enabled_by_id

    q = session.query(ModuleGrant.user_id, ModuleGrant.permissions_json).filter(ModuleGrant.module_id == module_id)
    if user_ids is not None and len(user_ids) <= 500:
        q = q.filter(ModuleGrant.user_id.in_(user_ids))
    return {uid for uid, perms in q if permission in json.loads(perms or "[]") and enabled_by_id(uid, module_id)}


@note_events.before_commit
def record(session, changes):
    targets = _targets(session)
    if not targets:
        return
    shared = {}  # note id -> people it is shared with
    ids = [c.note_id for c in changes if c.user_id is None]
    for i in range(0, len(ids), 500):
        for note_id, uid in (session.query(NoteCollaborator.note_id, NoteCollaborator.user_id)
                             .filter(NoteCollaborator.note_id.in_(ids[i:i + 500]))):
            shared.setdefault(note_id, []).append(uid)
    per_person = {}  # (user, note) -> kind
    for c in changes:
        for uid in [c.user_id] if c.user_id is not None else [c.owner_id, *shared.get(c.note_id, ())]:
            old = per_person.get((uid, c.note_id))
            per_person[uid, c.note_id] = note_events.merge_kinds(old, c.kind) if old else c.kind
    people = {uid for uid, _ in per_person}
    cfg, now = current_app.config, utcnow()
    rows = []
    for mid, (events, permission) in targets.items():
        agreed = _agreed(session, mid, permission, people)
        rows += [{"module_id": mid, "user_id": uid, "note_id": note_id, "kind": kind, "uid": secrets.token_hex(12),
                  "rev": 1, "attempts": 0, "changed_at": now,
                  "due_at": now + timedelta(seconds=cfg["MODULE_WEBHOOK_DELAY"]),
                  "latest_at": now + timedelta(seconds=cfg["MODULE_WEBHOOK_MAX_WAIT"])}
                 for (uid, note_id), kind in per_person.items() if uid in agreed and f"note.{kind}" in events]
    for i in range(0, len(rows), 50):
        session.execute(_upsert(session, rows[i:i + 50]))


def _upsert(session, rows):
    """Insert rows; one that is already waiting takes the change in: a later due time (not past latest_at, and not
    sooner than a retry that is planned) and the kind both changes amount to (note_events.merge_kinds)."""
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    t = ModuleDelivery.__table__.c
    stmt = insert(ModuleDelivery.__table__).values(rows)
    new = stmt.excluded
    return stmt.on_conflict_do_update(index_elements=[t.module_id, t.user_id, t.note_id], set_={
        "kind": case(((t.kind == "created") & (new.kind == "updated"), "created"),
                     ((t.kind == "deleted") & (new.kind == "created"), "updated"), else_=new.kind),
        "rev": t.rev + 1,
        "changed_at": new.changed_at,
        "due_at": case((t.attempts > 0, t.due_at), (new.due_at > t.latest_at, t.latest_at), else_=new.due_at),
    })


# ---- Sending ----------------------------------------------------------------------------------------------------------

def sign(secret, message_id, timestamp, body):
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX))
    mac = hmac.new(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256)
    return "v1," + base64.b64encode(mac.digest()).decode()


def person_id(user_id, module_id):
    """How a module's server tells people apart: a stable id that says nothing about them and differs per module."""
    key = str(current_app.config["SECRET_KEY"]).encode()
    return hmac.new(key, f"webhook-person:{module_id}:{user_id}".encode(), hashlib.sha256).hexdigest()[:24]


def _message(url, secret, message_id, body):
    stamp = int(time.time())
    return {"url": url, "body": body, "headers": {
        "Content-Type": "application/json", "User-Agent": "Notes-Webhooks/1", "webhook-id": message_id,
        "webhook-timestamp": str(stamp), "webhook-signature": sign(secret, message_id, stamp, body)}}


def _body(event, at, data):
    return json.dumps({"type": event, "timestamp": iso(at), "data": data}, ensure_ascii=False,
                      separators=(",", ":")).encode()


def _send(message, allow_private):
    if message is None:
        return OURS
    try:
        answer = safe_http.post(message["url"], message["body"], message["headers"], allow_private=allow_private)
    except safe_http.Refused as e:
        return Sent(False, str(e), final=False, busy=True)
    except Exception:  # noqa: BLE001 - one message must not stop the others
        log.exception("sending a webhook to %s failed", message["url"])
        return OURS
    if 200 <= answer.status < 300:
        return Sent(True, None, final=False, busy=False)
    return Sent(False, f"Answered with status {answer.status}", final=answer.status == 410,
                busy=answer.status == 429 or answer.status >= 500)


def _data(row, hook, user, module_id):
    """What the message says about the note, or None when there is nothing to send any more."""
    from .rpc import note_view

    note = db.session.get(Note, row.note_id)
    base = {"module": module_id, "person": person_id(user.id, module_id)}
    if row.kind == "deleted":
        return {**base, "note": {"id": row.note_id}}
    if note is None or note.purged or note.deleted_at is not None or note.permission_for(user) is None:
        return None
    if hook["include"] == "note":
        return {**base, "note": note_view(user, note, True)}
    return {**base, "note": {"id": note.id, "updated_at": iso(note.updated_at)}}


def deliver_due(now=None):
    """Send what is due. Returns how many messages were looked at."""
    from . import active_packages, hook_permission

    now = now or utcnow()
    rows = (ModuleDelivery.query.filter(ModuleDelivery.due_at <= now).order_by(ModuleDelivery.due_at)
            .limit(BATCH).all())
    if not rows:
        return 0
    hooks = {h.module_id: h for h in ModuleHook.query.filter(ModuleHook.active.is_(True))}
    packages = active_packages()
    queues, dropped = {}, []  # module id -> [(row facts, message, or None when it couldn't be made)]
    for mid in {r.module_id for r in rows}:
        mine = [r for r in rows if r.module_id == mid]
        hook = packages[mid].manifest.get("webhook") if mid in packages and mid in hooks else None
        agreed = _agreed(db.session, mid, hook_permission(hook), {r.user_id for r in mine}) if hook else set()
        users = {u.id: u for u in User.query.filter(User.id.in_(agreed), User.is_active.is_(True))} if agreed else {}
        for r in mine:
            message = None
            try:
                data = _data(r, hook, users[r.user_id], mid) if r.user_id in users else None
                if data is None:
                    dropped.append((r.id, r.rev))
                    continue
                message = _message(hook["url"], hooks[mid].secret, f"msg_{r.uid}_{r.rev}",
                                   _body(f"note.{r.kind}", r.changed_at, data))
            except Exception:  # noqa: BLE001 - one note must not stop the others
                log.exception("making a webhook message for %s failed", mid)
            queues.setdefault(mid, []).append(
                ({"id": r.id, "rev": r.rev, "attempts": r.attempts, "user_id": r.user_id, "note_id": r.note_id}, message))
    for row_id, rev in dropped:
        _done(row_id, rev)
    versions = {mid: packages[mid].version for mid in queues}
    allow_private = current_app.config["MODULE_WEBHOOK_ALLOW_PRIVATE"]
    count = len(rows)
    db.session.commit()  # nothing is held open while waiting for other servers

    def send_all(queue):
        out, began = [], time.monotonic()
        for facts, message in queue:
            out.append((facts, _send(message, allow_private)))
            if out[-1][1].busy or time.monotonic() - began > TURN:
                break
        return out

    if queues:
        with ThreadPoolExecutor(max_workers=min(AT_ONCE, len(queues))) as pool:
            sending = {pool.submit(send_all, queue): mid for mid, queue in queues.items()}
            # Each module's results are kept as soon as they are known, so nothing that happens to another one's sends
            # these messages again.
            for done in as_completed(sending):
                mid = sending[done]
                try:
                    sent = done.result()
                    _note_results(mid, versions[mid], sent, [f for f, _ in queues[mid][len(sent):]])
                    db.session.commit()
                except Exception:  # noqa: BLE001
                    db.session.rollback()
                    log.exception("keeping the webhook results of %s failed", mid)
    return count


def _done(row_id, rev):
    """Forget a message, unless another change joined it meanwhile (that one is still to send)."""
    ModuleDelivery.query.filter_by(id=row_id, rev=rev).delete()


def _note_results(module_id, version, sent, waiting):
    now = utcnow()
    hook = db.session.get(ModuleHook, module_id)
    for facts, (ok, why, final, _) in sent:
        attempts = facts["attempts"] + 1
        if ok or final or attempts > len(RETRY_AFTER):
            _done(facts["id"], facts["rev"])
            db.session.add(ModuleAudit(user_id=facts["user_id"], module_id=module_id, version=version,
                                       method="webhook", kind="hook", outcome="ok" if ok else "error",
                                       note_id=facts["note_id"], count=attempts))
            # What joined it in the meantime starts afresh.
            ModuleDelivery.query.filter_by(id=facts["id"]).update({"attempts": 0})
        else:
            due = now + timedelta(seconds=RETRY_AFTER[attempts - 1])
            ModuleDelivery.query.filter_by(id=facts["id"]).update({"attempts": attempts, "due_at": due})
        if hook is not None and ok:
            hook.last_ok_at, hook.last_error, hook.last_error_at = now, None, None
        elif hook is not None:
            hook.last_error, hook.last_error_at = why[:200], now
    if waiting:  # for a receiver in trouble; for a slow one only to the back of the line
        pause = RETRY_AFTER[0] if sent[-1][1].busy else 0
        ModuleDelivery.query.filter(ModuleDelivery.id.in_([f["id"] for f in waiting])).update(
            {"due_at": now + timedelta(seconds=pause)})


def run(app, every=5):
    """The sending loop: a thread of the "main" worker."""
    while True:
        n = 0
        with app.app_context():
            try:
                n = deliver_due()
            except Exception:  # noqa: BLE001
                log.exception("sending webhooks failed")
                db.session.rollback()
            finally:
                db.session.remove()
        if n < BATCH:
            time.sleep(every)


# ---- Admin ------------------------------------------------------------------------------------------------------------

def summary(module_id, manifest, secret=False):
    """The webhook of a module's active version for Admin, or None."""
    hook, row = manifest.get("webhook"), db.session.get(ModuleHook, module_id)
    if not hook or row is None:
        return None
    return {**hook, "last_ok_at": iso(row.last_ok_at), "last_error": row.last_error,
            "last_error_at": iso(row.last_error_at),
            "waiting": ModuleDelivery.query.filter_by(module_id=module_id).count(),
            **({"secret": row.secret} if secret else {})}


def renew_secret(module_id):
    db.session.get(ModuleHook, module_id).secret = new_secret()
    db.session.commit()


def send_test(module_id, manifest):
    """Send a "webhook.test" message now. Returns {ok, error}."""
    row, hook = db.session.get(ModuleHook, module_id), manifest["webhook"]
    message = _message(hook["url"], row.secret, f"msg_test_{secrets.token_hex(12)}",
                       _body("webhook.test", utcnow(), {"module": module_id}))
    allow_private = current_app.config["MODULE_WEBHOOK_ALLOW_PRIVATE"]
    db.session.commit()
    sent = _send(message, allow_private)
    return {"ok": sent.ok, "error": sent.why}
