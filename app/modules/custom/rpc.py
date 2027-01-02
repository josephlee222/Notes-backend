"""What custom modules may ask the server for, on behalf of the signed-in person.

A module runs in a frame with no origin (sandbox without allow-same-origin), so it never sees the person's token. It
posts a request to the app (the SDK, module-sdk/ in the web repo); the app checks the method against the module's
permissions and forwards it here with the person's token:

    POST /api/ext/<module id>/rpc  {"method": "notes.list", "params": {...}}

The server checks again, on its own: the module is installed and on for this person, the person agreed to the
permission the method needs (else 403 code consent_needed), and the per-person limits (all calls are counted in each web
process on its own, changes in the database). Every call is written to module_audit (ids and counts only). Consent is
recorded with POST /api/modules/<id>/consent, for what the person was shown: all that the module needs at once, and what is
optional when it asks for it.

Methods (the ones marked 2 came with host API 2, and so did the fields with a *):
  notes.list   notes.read   {query?, label?, nested*?, archived? (false), templates? (false), limit? (20, up to 200),
               offset?} -> {notes, total}; nested: also notes with a label under this one ("Board" finds "Board/Done");
               templates: also the person's note templates, which aren't notes to anyone else
  notes.get    notes.read   {id} -> {note}
  notes.create notes.write  {title?, content?, tags?, color?, pinned?, reminder_at*?} -> {note}
  notes.update notes.write  {id, updated_at?, title?, content?, tags?, color?, pinned?, archived?, reminder_at*?} ->
               {note}; with updated_at, a note changed since gives 409 code conflict (and the note as it is now)
  notes.updateMany 2 notes.write  {ids (up to 200), add_labels?, remove_labels?, color?, pinned?, archived?,
               reminder_at?} -> {notes, failed: [{id, code}]}: organise several notes in one go
  labels.list  labels.read  {} -> {labels: [{name, count}]}
  labels.rename 2 notes.write  {from, to} -> {changed}: on all the person's notes, with the labels under it
  storage.*    storage      small JSON values the module keeps for this person (storage.py)
  packages.asked packages   {} -> {asked}: what the person asked an admin to install through this module (asked.py)
  gallery.*    gallery      what people share in the module for others to take a copy of (gallery.py)
A picture isn't JSON, so it has an address of its own (permission uploads): POST /api/ext/<module id>/uploads, the file in
the multipart field "file" -> {id, url, width, height, size, mime_type}. It is one of the person's files like those in their
notes: it counts towards their quota, and is deleted some time after nothing uses it (file_uses.py; what the module keeps in
storage counts as a use, so it has to keep the url there or put it in a note).
A module that makes modules (permission packages) offers a zip to the app, which asks here what is in it, shows that to the
person and lets them save it or, if they are an admin, install it (POST /api/admin/modules/packages, which the module can't
reach): POST /api/ext/<module id>/packages, the zip in "file" -> look_at() in __init__.py and `asked`, what the person asked
for of that module before, or 422 with what is wrong. Anyone else can ask an admin for it: POST .../packages/ask, the zip and
their `words` (asked.py). That only the app does, when the person presses the button in its window.
Notes carry tasks* ({done, total} checklist items, or null), due* (the earliest date of an open one) and reminder_at*;
in lists an excerpt instead of the text, and image* (the address of the first picture, or null). `template` says whether
it is a note template. A reminder may repeat (app/repeat.py), which modules aren't told: reminder_at is the next time then,
writing one moves only that time, and null ends the reminder.
Locked notes are listed without their text and can't be read or changed by modules. How a note is organised (labels,
colour, pin, archive, reminder) is each person's own, so that can change on notes shared with them to view, too.
"""
import json
import re
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from ... import tasks
from ...extensions import db, write_lock
from ...models import ModuleAudit, ModuleGrant, Note, iso, prefetch_notes, utcnow
from ...services import notes as svc
from ...services.plain import plain_snippet
from ...utils import APIError, admin_required, login_required, parse_dt
from . import asked, gallery, storage, tries, webhooks
from .errors import RpcError
from .params import _flag, _int, _text

bp = Blueprint("module_rpc", __name__, url_prefix="/api")

NOTE_FIELDS = ("title", "content", "tags", "color", "pinned", "archived", "reminder_at")
# What a person may change for themselves on any note they can see (notes.PERSONAL_FIELDS).
OWN_FIELDS = ("tags", "color", "pinned", "archived", "reminder_at")
MAX_LIST = 200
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
    if kind == "upload" and not _take_slot((user.id, module_id, kind), cfg["MODULE_WRITES_PER_MINUTE"]):
        return f"Too many files: the limit is {cfg['MODULE_WRITES_PER_MINUTE']} a minute"  # (also many at once)
    if kind in ("write", "upload"):  # changes to notes, and new files: as many of each
        now = utcnow()
        q = ModuleAudit.query.filter(ModuleAudit.user_id == user.id, ModuleAudit.module_id == module_id,
                                     ModuleAudit.kind == kind, ModuleAudit.outcome == "ok")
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
    now = now or utcnow()
    ModuleAudit.query.filter(ModuleAudit.created_at < now - timedelta(days=days)).delete()
    asked.tidy(now)
    tries.tidy()


# ---- Methods ----------------------------------------------------------------------------------------------------------

def _reminders_on(user):
    """Reminders are a feature of their own: a person who turned them off neither sees nor sets them here."""
    from .. import enabled_by_id

    return enabled_by_id(user.id, "reminders")


def note_views(user, notes):
    reminders = _reminders_on(user)
    return [note_view(user, n, False, reminders) for n in notes]


def note_view(user, n, full, reminders=None):
    """A note as modules see it: all of it, or with an excerpt. A locked one has neither title nor text."""
    m = n.settings_for(user) or n
    out = {"id": n.id, "updated_at": iso(n.updated_at), "edited_at": iso(n.edited_at or n.updated_at),
           "created_at": iso(n.created_at), "tags": m.tags,
           "pinned": bool(m.pinned), "archived": bool(m.archived), "color": m.color,
           "permission": n.permission_for(user), "shared": n.user_id != user.id, "locked": svc.is_locked(n),
           "template": bool(n.is_template)}
    if out["locked"]:
        out["title"] = None
        return out
    out["title"] = n.title
    if reminders is None:
        reminders = _reminders_on(user)
    out["reminder_at"] = iso(m.reminder_at) if reminders else None
    out["tasks"] = tasks.counts(n.content)
    out["due"] = min((t["due"] for t in tasks.tasks_in(n.content) if not t["done"] and tasks.valid_day(t["due"])),
                     default=None) if out["tasks"] else None
    if full:
        out["content"] = n.content or ""
    else:
        # (checklist items stay out: `tasks` counts them)
        out["excerpt"] = plain_snippet(n.content, EXCERPT, " ", todo=False)
        out["image"] = cover(n.content or "")
    return out


# (Every repeat has an end, so a note made of thousands of "[" can't keep the server busy.)
# (An address may have brackets of its own, as in ".../Mercury_(planet)".)
_IMAGE = re.compile(r"!\[[^\[\]\n]{0,500}\]\([ \t]{0,9}<?((?:[^\s()<>]|\([^\s()<>]{0,500}\))++)"
                    r"(?:[^()\n]|\([^()\n]{0,500}\)){0,500}\)")
_AUDIO = re.compile(r"\.(webm|ogg|oga|mp3|m4a|wav|aac|opus)$", re.I)
_UPLOAD = re.compile(r"/uploads/[0-9a-fA-F-]{36}\.(?:jpe?g|png|webp)$")
EXCERPT = 200


def cover(content):
    """The address of a note's first picture, a small copy when it was uploaded here; None without one."""
    for m in _IMAGE.finditer(content):
        url = m.group(1)
        if url.startswith("/uploads/"):
            url = (current_app.config.get("PUBLIC_URL") or request.url_root).rstrip("/") + url
        if re.match(r"https?://", url) and not _AUDIO.search(url.split("?")[0]):
            return f"{url}?w=320" if _UPLOAD.search(url) else url
    return None


def _labels(v, key="tags"):
    if not isinstance(v, list) or not all(isinstance(t, str) for t in v):
        raise RpcError(f"\"{key}\" must be a list of labels")
    return v


def _fields(user, params, allowed=NOTE_FIELDS):
    data = {}
    for k in allowed:
        if k not in params:
            continue
        v = params[k]
        if k in ("title", "content", "color", "reminder_at") and v is not None and not isinstance(v, str):
            raise RpcError(f"\"{k}\" must be text")
        if k in ("pinned", "archived") and not isinstance(v, bool):
            raise RpcError(f"\"{k}\" must be true or false")
        if k == "tags":
            _labels(v)
        if k == "reminder_at" and not _reminders_on(user):
            raise RpcError("Reminders are turned off in Settings › Features", 403, code="reminders_off")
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
    notes, total = svc.search(user, text=_text(p, "query", 200) or None, label=_text(p, "label", 255) or None,
                              nested=_flag(p, "nested"), archived=archived,
                              is_template=None if _flag(p, "templates") else False, limit=limit, offset=offset)
    ctx["count"] = len(notes)
    return {"notes": note_views(user, notes), "total": total}


def m_notes_get(user, p, ctx):
    n = _readable(user, p.get("id"))
    ctx["note_id"] = n.id
    return {"note": note_view(user, n, True)}


def m_notes_create(user, p, ctx):
    data = _fields(user, p)
    data.pop("archived", None)
    n = svc.create(user, data, source=ctx["source"], app_name=ctx["source"])
    ctx["note_id"] = n.id
    return {"note": note_view(user, n, True)}


def m_notes_update(user, p, ctx):
    n = _readable(user, p.get("id"))
    ctx["note_id"] = n.id
    data = _fields(user, p)
    if n.permission_for(user) not in ("owner", "edit") and not all(k in OWN_FIELDS for k in data):
        raise RpcError("You can only view this note", 403, code="read_only")
    if "updated_at" in p:
        expected = parse_dt(p.get("updated_at"), "updated_at")
        if expected is None or abs((n.updated_at - expected).total_seconds()) > 0.001:
            raise RpcError("The note changed since you read it", 409, code="conflict", note=note_view(user, n, True))
    if not data:
        raise RpcError("Send at least one of: " + ", ".join(NOTE_FIELDS))
    svc.edit(user, n, data, source=ctx["source"])
    return {"note": note_view(user, n, True)}


def m_notes_update_many(user, p, ctx):
    """Labels, colour, pin, archive and reminder of up to MAX_LIST notes, saved together. Only what is the person's own
    to change, never the text, so nothing here can conflict with someone's writing."""
    ids = p.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > MAX_LIST or not all(isinstance(i, str) and i for i in ids):
        raise RpcError(f"\"ids\" must be a list of 1 to {MAX_LIST} note ids")
    if "title" in p or "content" in p or "tags" in p:
        raise RpcError("notes.updateMany changes how notes are organised: use add_labels and remove_labels for labels, "
                       "and notes.update for text")
    data = _fields(user, p, [k for k in OWN_FIELDS if k != "tags"])
    add, remove = _labels(p.get("add_labels", []), "add_labels"), _labels(p.get("remove_labels", []), "remove_labels")
    if not data and not add and not remove:
        raise RpcError("Send at least one of: add_labels, remove_labels, " + ", ".join(k for k in OWN_FIELDS if k != "tags"))
    ids = list(dict.fromkeys(ids))
    found = prefetch_notes(svc.accessible_query(user).filter(
        Note.id.in_(ids), Note.deleted_at.is_(None), Note.purged.is_(False)).all(), user)
    by_id = {n.id: n for n in found}
    changed, failed = [], []
    for i in ids:
        n = by_id.get(i)
        if n is None or svc.is_locked(n):
            failed.append({"id": i, "code": "locked" if n else "not_found"})
        else:
            changed.append(n)
    svc.organise(user, changed, data, add, remove)
    ctx["count"] = len(changed)
    return {"notes": note_views(user, changed), "failed": failed}


def m_labels_rename(user, p, ctx):
    old, new = _text(p, "from", 255), _text(p, "to", 255)
    if not (old or "").strip() or not (new or "").strip():
        raise RpcError("Send \"from\" and \"to\"")
    ctx["count"] = svc.rename_label(user, old, new)["notes"]
    return {"changed": ctx["count"]}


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
    "notes.updateMany": (m_notes_update_many, "notes.write", "write"),
    "labels.list": (m_labels_list, "labels.read", "read"),
    "labels.rename": (m_labels_rename, "notes.write", "write"),
    **storage.METHODS,
    **asked.METHODS,
    **gallery.METHODS,
}


def _package(user, module_id):
    """The module's active package, if it is installed and on for this person."""
    from .. import ModuleOff, enabled_by_id
    from . import active_packages

    row = active_packages().get(module_id)
    if row is None:
        raise RpcError("Module not found", 404, code="no_module")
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
    return _run(user, row, method, perm, kind, lambda ctx: handler(user, params, ctx))


@bp.post("/ext/<module_id>/uploads")
@login_required
def add_upload(user, module_id):
    """A picture the module adds to the person's files (see the top of this file)."""
    row = _package(user, module_id)
    return _run(user, row, "uploads.add", "uploads", "upload", lambda ctx: _save_picture(user, ctx))


def _save_picture(user, ctx):
    from ...uploads import HEAD_BYTES, _image_dict, sniff_audio

    too_big = RpcError(f"Pictures can be up to {current_app.config['MAX_CONTENT_LENGTH'] // 2**20} MB", 413, code="too_big")
    try:
        file = request.files.get("file")
    except RequestEntityTooLarge:
        raise too_big from None
    if file is None:
        raise RpcError("Send the picture in the multipart field \"file\"")
    head = file.stream.read(HEAD_BYTES)
    file.stream.seek(0)
    not_one = RpcError("Only PNG, JPEG, GIF and WebP pictures can be uploaded here", 415, code="not_a_picture")
    if sniff_audio(head):
        raise not_one  # (save_upload takes sound, too)
    try:
        img = svc.save_upload(user, file.stream, file.filename or "picture")
    except svc.QuotaFull as e:
        raise RpcError(e.message, e.status, code="quota_full") from None
    except APIError as e:
        raise {415: not_one, 413: too_big}.get(e.status, e) from None
    ctx["count"] = 1
    made = _image_dict(img, ocr=False)
    return {k: made[k] for k in ("id", "url", "width", "height", "size", "mime_type")}


@bp.post("/ext/<module_id>/packages")
@login_required
def offer_package(user, module_id):
    """What is in a zip that the module made (see the top of this file). Nothing is kept or installed."""
    from . import look_at

    def look(data, builtin_ids):
        about = look_at(data, builtin_ids)
        return {**about, "asked": asked.for_module(user.id, about["id"])}

    row = _package(user, module_id)
    return _run(user, row, "packages.offer", "packages", "upload", lambda ctx: _with_package(look))


@bp.post("/ext/<module_id>/packages/ask")
@login_required
def ask_for_package(user, module_id):
    """Ask an admin to install it (asked.py)."""
    def ask(data, builtin_ids):
        return {"asked": asked.add(user, module_id, data, request.form.get("words", ""), builtin_ids)}

    row = _package(user, module_id)
    return _run(user, row, "packages.ask", "packages", "upload", lambda ctx: _with_package(ask))


def _with_package(work):
    """work(the zip that was sent, the ids of the built-in modules)."""
    from .. import ALL_MODULES
    from . import PackageError

    too_big = f"The package is over {current_app.config['MODULE_MAX_ZIP_MB']:g} MB"
    try:
        file = request.files.get("file")
    except RequestEntityTooLarge:
        raise RpcError(too_big, 413, code="bad_package") from None
    if file is None:
        raise RpcError("Send the zip in the multipart field \"file\"")
    try:
        return work(file.read(), set(ALL_MODULES))
    except PackageError as e:
        raise RpcError(str(e), 422, code="bad_package") from None


@bp.post("/ext/<module_id>/gallery")
@login_required
def share_in_gallery(user, module_id):
    """Share something in the module's gallery, or share it again (gallery.share)."""
    row = _package(user, module_id)
    body = request.get_json(silent=True) or {}
    return _run(user, row, "gallery.share", "gallery", "store", lambda ctx: gallery.share(user, body, ctx))


@bp.post("/ext/<module_id>/gallery/<item_id>/report")
@login_required
def report_in_gallery(user, module_id, item_id):
    """Tell the admins about something in the module's gallery (gallery.report)."""
    row = _package(user, module_id)
    body = request.get_json(silent=True) or {}
    return _run(user, row, "gallery.report", "gallery", "store", lambda ctx: gallery.report(user, item_id, body, ctx))


def _run(user, row, method, perm, kind, work):
    """The answer to a module's call, when the module may make it. work(ctx) does it. Every call is written down: here, unless
    work() did so itself (ctx["audited"])."""
    from . import optional

    module_id = row.module_id
    if perm not in [*row.manifest["permissions"], *optional(row.manifest)]:
        _audit(user, module_id, row.version, method, kind, "denied")
        raise RpcError(f"{row.name} didn't ask for {perm} in its module.json", 403, code="not_declared")
    if perm not in granted(user.id, module_id):
        _audit(user, module_id, row.version, method, kind, "denied")
        raise RpcError(f"Allow {row.name} to use {perm} first", 403, code="consent_needed", permission=perm)
    why = _limited(user, module_id, kind)
    if why:
        _audit(user, module_id, row.version, method, kind, "limited")
        raise RpcError(why, 429, code="rate_limited")
    ctx = {"module_id": module_id, "version": row.version, "source": f"{row.name} (module)", "note_id": None, "count": 0,
           "audited": False}
    try:
        result = work(ctx)
    except APIError as e:
        _audit(user, module_id, row.version, method, kind, {409: "conflict", 429: "limited"}.get(e.status, "error"),
               ctx["note_id"], ctx["count"])
        raise
    if not ctx["audited"]:
        _audit(user, module_id, row.version, method, kind, "ok", ctx["note_id"], ctx["count"])
    return jsonify({"result": result})


def _updated_meanwhile(user, row):
    from .. import as_list

    db.session.rollback()  # nothing is kept, and nobody has to wait for the list
    raise RpcError(f"{row.name} was updated. Reload the app.", 409, code="consent_changed", modules=as_list(user))


@bp.post("/modules/<module_id>/consent")
@login_required
def consent(user, module_id):
    """Agree to what the module asks for: {"allow": true, "permissions": [what the person was shown]}. When its active
    version asks for something that wasn't on the screen (it was updated meanwhile), nothing is granted: 409 code
    consent_changed with the `modules` list as it is now, to ask again. {"allow": false} takes it all back.

    With "optional": [...] it is about these alone, which the module asked for while it was open: allowed as well, or taken
    back. consent_changed here: the version that runs now doesn't have one of them, or needs a yes to all it asks for first."""
    from .. import as_list
    from . import active_packages, asked_before, asks, optional

    row = active_packages().get(module_id)
    if row is None:
        raise RpcError("Module not found", 404, code="no_module")
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    allow, later = body.get("allow", True), body.get("optional")
    if not isinstance(allow, bool):
        raise RpcError("Send {\"allow\": true|false}")
    if later is not None and not (isinstance(later, list) and later and all(isinstance(p, str) for p in later)):
        raise RpcError("\"optional\" must be a list of permissions")
    write_lock()  # two of these at once would otherwise both start from what was allowed before
    have, wanted, extra = set(granted(user.id, module_id)), asks(row.manifest), optional(row.manifest)
    if later is not None:
        if not allow:
            grant(user, module_id, have.difference(later), row.version)
        elif have.issuperset(wanted) and {*wanted, *extra}.issuperset(later):
            grant(user, module_id, [*wanted, *have.intersection(extra), *later], row.version)
        else:
            _updated_meanwhile(user, row)
    elif allow:
        shown = body.get("permissions")
        if shown is None:
            # A web app from before it said what it showed. Its list may be from before the last update.
            shown = asked_before(module_id, row.manifest)
        if not isinstance(shown, list) or not all(isinstance(p, str) for p in shown):
            raise RpcError("\"permissions\" must be a list of what the person was shown")
        if not {*have, *shown}.issuperset(wanted):
            _updated_meanwhile(user, row)
        grant(user, module_id, [*wanted, *have.intersection(extra)], row.version)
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
