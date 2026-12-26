"""What custom modules may ask the server for, on behalf of the signed-in person.

A module runs in a frame with no origin (sandbox without allow-same-origin), so it never sees the person's token. It
posts a request to the app (the SDK, module-sdk/ in the web repo); the app checks the method against the module's
permissions and forwards it here with the person's token:

    POST /api/ext/<module id>/rpc  {"method": "notes.list", "params": {...}}

The server checks again, on its own: the module is installed and on for this person, the person agreed to the
permission the method needs (else 403 code consent_needed), and the per-person limits. Every call is written to
module_audit (ids and counts only). Consent is recorded with POST /api/modules/<id>/consent.

Methods (host API 1):
  notes.list   notes.read   {query?, label?, archived? (false), limit? (20, up to 50), offset?} -> {notes, total}
  notes.get    notes.read   {id} -> {note}
  notes.create notes.write  {title?, content?, tags?, color?, pinned?} -> {note}
  notes.update notes.write  {id, updated_at?, title?, content?, tags?, color?, pinned?, archived?} -> {note};
               with updated_at, a note changed since gives 409 code conflict (and the note as it is now)
  labels.list  labels.read  {} -> {labels: [{name, count}]}
  storage.*    storage      small JSON values the module keeps for this person (storage.py)
Locked notes are listed without their text and can't be read or changed by modules.
"""
import json
import re
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from ...extensions import db
from ...models import ModuleAudit, ModuleGrant, iso, utcnow
from ...services import notes as svc
from ...utils import APIError, admin_required, login_required, parse_dt
from . import storage, webhooks
from .errors import RpcError

bp = Blueprint("module_rpc", __name__, url_prefix="/api")

NOTE_FIELDS = ("title", "content", "tags", "color", "pinned", "archived")
MAX_LIST = 50
_mutex = threading.Lock()
_recent = defaultdict(deque)


# ---- Grants -----------------------------------------------------------------------------------------------------------

def granted(user_id, module_id):
    row = db.session.get(ModuleGrant, (user_id, module_id))
    return row.permissions if row else []


def grants_for(user_id):
    """{module id: [permissions]} for one person (sent with their modules list)."""
    return {r.module_id: r.permissions for r in ModuleGrant.query.filter_by(user_id=user_id).all()}


def grant(user, module_id, permissions, version):
    row = db.session.get(ModuleGrant, (user.id, module_id))
    if row is None:
        row = ModuleGrant(user_id=user.id, module_id=module_id)
        db.session.add(row)
    row.permissions_json = json.dumps(sorted(set(permissions)))
    row.version = version
    row.granted_at = utcnow()
    db.session.commit()


def drop_grants(module_id):
    ModuleGrant.query.filter_by(module_id=module_id).delete()


# ---- Limits and audit -------------------------------------------------------------------------------------------------

def _take_slot(key, limit, now=None):
    now = time.monotonic() if now is None else now
    with _mutex:
        q = _recent[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def reset_limits():
    """For tests."""
    with _mutex:
        _recent.clear()


def _limited(user, module_id, kind):
    cfg = current_app.config
    if not _take_slot((user.id, module_id), cfg["MODULE_CALLS_PER_MINUTE"]):
        return f"Too many requests: the limit is {cfg['MODULE_CALLS_PER_MINUTE']} a minute"
    if kind == "write":
        now = utcnow()
        q = ModuleAudit.query.filter(ModuleAudit.user_id == user.id, ModuleAudit.module_id == module_id,
                                     ModuleAudit.kind == "write", ModuleAudit.outcome == "ok")
        if q.filter(ModuleAudit.created_at > now - timedelta(minutes=1)).count() >= cfg["MODULE_WRITES_PER_MINUTE"]:
            return f"Too many changes: the limit is {cfg['MODULE_WRITES_PER_MINUTE']} a minute"
        if q.filter(ModuleAudit.created_at > now - timedelta(days=1)).count() >= cfg["MODULE_WRITES_PER_DAY"]:
            return f"The daily limit of {cfg['MODULE_WRITES_PER_DAY']} changes is reached"
    return None


def _audit(user, module_id, version, method, kind, outcome, note_id=None, count=0):
    try:
        db.session.rollback()  # nothing half-done from a failed call goes in with the row
        db.session.add(ModuleAudit(user_id=user.id, module_id=module_id, version=version, method=method[:40],
                                   kind=kind, outcome=outcome, note_id=note_id, count=count))
        db.session.commit()
    except Exception:  # noqa: BLE001 - the audit must never turn a good answer into an error
        db.session.rollback()
        current_app.logger.exception("module audit write failed")


def prune(now=None):
    days = current_app.config["MCP_AUDIT_RETENTION_DAYS"]
    ModuleAudit.query.filter(ModuleAudit.created_at < (now or utcnow()) - timedelta(days=days)).delete()


# ---- Methods ----------------------------------------------------------------------------------------------------------

def note_view(user, n, full):
    """A note as modules see it: all of it, or with an excerpt. A locked one has neither title nor text."""
    m = n.settings_for(user) or n
    out = {"id": n.id, "updated_at": iso(n.updated_at), "created_at": iso(n.created_at), "tags": m.tags,
           "pinned": bool(m.pinned), "archived": bool(m.archived), "color": m.color,
           "permission": n.permission_for(user), "shared": n.user_id != user.id, "locked": svc.is_locked(n)}
    if out["locked"]:
        out["title"] = None
        return out
    out["title"] = n.title
    if full:
        out["content"] = n.content or ""
    else:
        text = re.sub(r"\s+", " ", n.content or "").strip()
        out["excerpt"] = text[:200] + ("…" if len(text) > 200 else "")
    return out


def _int(params, key, default, lo, hi):
    v = params.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise RpcError(f"\"{key}\" must be a whole number from {lo} to {hi}")
    return v


def _text(params, key, limit=None):
    v = params.get(key)
    if v is None:
        return None
    if not isinstance(v, str) or (limit and len(v) > limit):
        raise RpcError(f"\"{key}\" must be text" + (f" of up to {limit} characters" if limit else ""))
    return v


def _fields(params):
    data = {}
    for k in NOTE_FIELDS:
        if k not in params:
            continue
        v = params[k]
        if k in ("title", "content", "color") and v is not None and not isinstance(v, str):
            raise RpcError(f"\"{k}\" must be text")
        if k in ("pinned", "archived") and not isinstance(v, bool):
            raise RpcError(f"\"{k}\" must be true or false")
        if k == "tags" and (not isinstance(v, list) or not all(isinstance(t, str) for t in v)):
            raise RpcError("\"tags\" must be a list of labels")
        data[k] = v
    return data


def _readable(user, note_id):
    if not isinstance(note_id, str) or not note_id:
        raise RpcError("\"id\" must be a note id")
    n = svc.get_note(user, note_id, "view")
    if n.deleted_at is not None or n.purged:
        raise RpcError("Note not found", 404)
    if svc.is_locked(n):
        raise RpcError("This note is locked; modules can't open it", 403, code="locked")
    return n


def m_notes_list(user, p, ctx):
    limit = _int(p, "limit", 20, 1, MAX_LIST)
    offset = _int(p, "offset", 0, 0, 100000)
    archived = p.get("archived", False)
    if archived not in (True, False, None):
        raise RpcError("\"archived\" must be true, false or null")
    notes, total = svc.search(user, text=_text(p, "query", 200) or None, label=_text(p, "label", 200) or None,
                              archived=archived, limit=limit, offset=offset)
    ctx["count"] = len(notes)
    return {"notes": [note_view(user, n, False) for n in notes], "total": total}


def m_notes_get(user, p, ctx):
    n = _readable(user, p.get("id"))
    ctx["note_id"] = n.id
    return {"note": note_view(user, n, True)}


def m_notes_create(user, p, ctx):
    data = _fields(p)
    data.pop("archived", None)
    n = svc.create(user, data, source=ctx["source"], app_name=ctx["source"])
    ctx["note_id"] = n.id
    return {"note": note_view(user, n, True)}


def m_notes_update(user, p, ctx):
    n = _readable(user, p.get("id"))
    ctx["note_id"] = n.id
    if n.permission_for(user) not in ("owner", "edit"):
        raise RpcError("You can only view this note", 403, code="read_only")
    if "updated_at" in p:
        expected = parse_dt(p.get("updated_at"), "updated_at")
        if expected is None or abs((n.updated_at - expected).total_seconds()) > 0.001:
            raise RpcError("The note changed since you read it", 409, code="conflict", note=note_view(user, n, True))
    data = _fields(p)
    if not data:
        raise RpcError("Send at least one of: " + ", ".join(NOTE_FIELDS))
    svc.edit(user, n, data, source=ctx["source"])
    return {"note": note_view(user, n, True)}


def m_labels_list(user, p, ctx):
    rows = svc.labels(user)
    ctx["count"] = len(rows)
    return {"labels": [{"name": name, "count": count} for name, count in rows]}


# method: (handler, permission, kind). kind: read, write (notes; limited per day) or store (the module's own data).
METHODS = {
    "notes.list": (m_notes_list, "notes.read", "read"),
    "notes.get": (m_notes_get, "notes.read", "read"),
    "notes.create": (m_notes_create, "notes.write", "write"),
    "notes.update": (m_notes_update, "notes.write", "write"),
    "labels.list": (m_labels_list, "labels.read", "read"),
    **storage.METHODS,
}


def _package(user, module_id):
    """The module's active package, if it is installed and on for this person."""
    from .. import ModuleOff, enabled_by_id
    from . import active_packages

    row = active_packages().get(module_id)
    if row is None:
        raise RpcError("No such module", 404)
    if not enabled_by_id(user.id, module_id):
        raise ModuleOff(module_id, None)
    return row


@bp.post("/ext/<module_id>/rpc")
@login_required
def rpc(user, module_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("method"), str):
        raise RpcError("Send {\"method\": ..., \"params\": {...}}")
    method = body["method"]
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise RpcError("\"params\" must be an object")
    row = _package(user, module_id)
    if method not in METHODS:
        raise RpcError(f"Unknown method {method[:40]}", 404, code="unknown_method")
    handler, perm, kind = METHODS[method]
    if perm not in row.manifest["permissions"]:
        _audit(user, module_id, row.version, method, kind, "denied")
        raise RpcError(f"{row.name} didn't ask for {perm} in its module.json", 403, code="not_declared")
    if perm not in granted(user.id, module_id):
        _audit(user, module_id, row.version, method, kind, "denied")
        raise RpcError(f"Allow {row.name} to use {perm} first", 403, code="consent_needed", permission=perm)
    why = _limited(user, module_id, kind)
    if why:
        _audit(user, module_id, row.version, method, kind, "limited")
        raise RpcError(why, 429, code="rate_limited")
    ctx = {"module_id": module_id, "source": f"{row.name} (module)", "note_id": None, "count": 0}
    try:
        result = handler(user, params, ctx)
    except APIError as e:
        _audit(user, module_id, row.version, method, kind, "conflict" if e.status == 409 else "error",
               ctx["note_id"], ctx["count"])
        raise
    _audit(user, module_id, row.version, method, kind, "ok", ctx["note_id"], ctx["count"])
    return jsonify({"result": result})


@bp.post("/modules/<module_id>/consent")
@login_required
def consent(user, module_id):
    """Agree to what the module's active version asks for ({"allow": true}), or take it back ({"allow": false})."""
    from .. import as_list
    from . import active_packages, asks

    row = active_packages().get(module_id)
    if row is None:
        raise RpcError("No such module", 404)
    allow = (request.get_json(silent=True) or {}).get("allow", True)
    if not isinstance(allow, bool):
        raise RpcError("Send {\"allow\": true|false}")
    if allow:
        grant(user, module_id, asks(row.manifest), row.version)
    else:
        ModuleGrant.query.filter_by(user_id=user.id, module_id=module_id).delete()
        db.session.commit()
    return jsonify(as_list(user))


@bp.delete("/modules/<module_id>/data")
@login_required
def delete_data(user, module_id):
    """Delete what the module kept for the signed-in person."""
    from .. import as_list

    storage.clear(user.id, module_id)
    return jsonify(as_list(user))


def _hook_manifest(module_id):
    from . import active_packages

    row = active_packages().get(module_id)
    if row is None or not row.manifest.get("webhook"):
        raise RpcError("This module has no webhook", 404)
    return row.manifest


@bp.get("/admin/modules/<module_id>/webhook")
@admin_required
def admin_webhook(admin, module_id):
    """The module's webhook with its signing secret, for setting up the server that receives it."""
    return jsonify(webhooks.summary(module_id, _hook_manifest(module_id), secret=True))


@bp.post("/admin/modules/<module_id>/webhook/secret")
@admin_required
def admin_webhook_secret(admin, module_id):
    """Replace the signing secret; the old one stops working at once."""
    manifest = _hook_manifest(module_id)
    webhooks.renew_secret(module_id)
    return jsonify(webhooks.summary(module_id, manifest, secret=True))


@bp.post("/admin/modules/<module_id>/webhook/test")
@admin_required
def admin_webhook_test(admin, module_id):
    """Send a test message (type "webhook.test") and say how the receiver answered: {ok, error}."""
    return jsonify(webhooks.send_test(module_id, _hook_manifest(module_id)))


@bp.get("/admin/modules/<module_id>/audit")
@admin_required
def admin_audit(admin, module_id):
    """The module's recent calls (newest first, up to 200) and counts by method and outcome for the last 7 days.
    kept_days: how long calls are kept."""
    from ...models import User

    since = utcnow() - timedelta(days=7)
    rows = (db.session.query(ModuleAudit, User.username).outerjoin(User, User.id == ModuleAudit.user_id)
            .filter(ModuleAudit.module_id == module_id).order_by(ModuleAudit.id.desc()).limit(200).all())
    totals = (db.session.query(ModuleAudit.method, ModuleAudit.outcome, db.func.count())
              .filter(ModuleAudit.module_id == module_id, ModuleAudit.created_at > since)
              .group_by(ModuleAudit.method, ModuleAudit.outcome).all())
    return jsonify({
        "kept_days": current_app.config["MCP_AUDIT_RETENTION_DAYS"],
        "calls": [{"at": iso(a.created_at), "user": name, "method": a.method, "kind": a.kind, "outcome": a.outcome,
                   "note_id": a.note_id, "count": a.count, "version": a.version} for a, name in rows],
        "week": [{"method": m, "outcome": o, "count": c} for m, o, c in totals],
    })
