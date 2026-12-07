import re
import uuid
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from .extensions import db
from .models import (AccessRevocation, Image, prefetch_notes, Note, NoteCollaborator, NotePresence, NoteVersion, User, iso,
                     new_share_id, utcnow)
from .utils import APIError, login_required, parse_dt

bp = Blueprint("notes", __name__, url_prefix="/api")

MAX_TAGS = 50


def _valid_id(note_id):
    try:
        return str(uuid.UUID(str(note_id)))
    except ValueError:
        raise APIError("Note id must be a UUID")


RANK = {"view": 1, "edit": 2, "owner": 3}
UPLOAD_REF = re.compile(r"/uploads/([0-9a-fA-F-]{36}\.[a-z0-9]{2,5})")
WIKI_LINK = re.compile(r"\[\[([^\[\]\n|]+)(?:\|[^\[\]\n]*)?\]\]")


def refresh_ocr_text(note):
    """Recompute note.ocr_text from the OCR text of images the note embeds."""
    if note.encrypted:
        note.ocr_text = None
        return
    names = list(dict.fromkeys(UPLOAD_REF.findall(note.content or "")))
    if not names:
        note.ocr_text = None
        return
    imgs = Image.query.filter(Image.filename.in_(names), Image.ocr_status == "done").all()
    text = "\n".join(i.ocr_text for i in imgs if i.ocr_text)
    note.ocr_text = text or None
COLORS_MAX = 32


def _get_note(user, note_id, need="view"):
    note = db.session.get(Note, _valid_id(note_id))
    perm = note.permission_for(user) if note is not None else None
    if perm is None:
        raise APIError("Note not found", 404)
    if RANK[perm] < RANK[need]:
        raise APIError("Only the owner can do that" if need == "owner" else "You only have view access", 403)
    return note


def _get_owned(user, note_id):
    return _get_note(user, note_id, "owner")


def _accessible_query(user):
    shared_ids = db.session.query(NoteCollaborator.note_id).filter(NoteCollaborator.user_id == user.id)
    return Note.query.filter(db.or_(Note.user_id == user.id, Note.id.in_(shared_ids)))


def revoke_all_collaborators(note, now):
    for c in note.collaborators.all():
        db.session.add(AccessRevocation(note_id=note.id, user_id=c.user_id, created_at=now))
        db.session.delete(c)


def clean_tags(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise APIError("tags must be an array of strings")
    out = []
    for t in value:
        if not isinstance(t, str):
            raise APIError("tags must be an array of strings")
        t = t.strip()[:64]
        if t and t.lower() not in {o.lower() for o in out}:
            out.append(t)
    return out[:MAX_TAGS]


def fold_folder(tags, folder):
    """Folders were merged into labels: add the folder name as a tag (case-insensitive dedupe)."""
    folder = clean_folder(folder)
    return clean_tags(list(tags) + [folder]) if folder else clean_tags(list(tags))


def clean_folder(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise APIError("folder must be a string or null")
    return value.strip()[:120] or None


def _touch(note, now):
    note.synced_at = now


def snapshot(note, now, force=False):
    """Save the note's current title/content as a version before it changes."""
    if note.encrypted or not (note.title or note.content):
        return
    latest = note.versions.first()
    if latest and latest.title == note.title and latest.content == note.content:
        return
    interval = timedelta(seconds=current_app.config["VERSION_INTERVAL_SECONDS"])
    if not force and latest and now - latest.created_at < interval:
        return
    db.session.add(NoteVersion(note_id=note.id, title=note.title, content=note.content, created_at=now))
    db.session.flush()
    limit = current_app.config["MAX_VERSIONS_PER_NOTE"]
    old = note.versions.offset(limit).all()
    for v in old:
        db.session.delete(v)


def purge(note, now):
    note.title = ""
    note.content = ""
    note.tags = []
    note.folder = None
    note.reminder_at = None
    note.share_id = None
    note.pinned = False
    note.purged = True
    note.deleted_at = note.deleted_at or now
    note.archived = False
    note.color = None
    note.is_template = False
    note.locked = False
    for v in note.versions:
        db.session.delete(v)
    revoke_all_collaborators(note, now)
    note.updated_at = now
    _touch(note, now)


def _apply(note, data, now, is_new=False, owner=True):
    if note.purged:
        return
    if not owner and "deleted" in data and bool(data.get("deleted")) != (note.deleted_at is not None):
        raise APIError("Only the owner can delete or restore this note", 403)
    for flag in ("archived", "is_template", "locked"):
        if flag in data:
            setattr(note, flag, bool(data.get(flag)))
    if "color" in data:
        c = data.get("color")
        if c is not None and not isinstance(c, str):
            raise APIError("color must be a string or null")
        note.color = (c or "").strip()[:COLORS_MAX] or None
    if "encrypted" in data:
        enc = data.get("encrypted")
        if enc is not None and not isinstance(enc, str):
            import json as _json
            enc = _json.dumps(enc)
        enc = enc or None
        if enc and len(enc) > 5_000_000:
            raise APIError("encrypted payload is too large", 413)
        if enc and not note.encrypted:
            if not owner:
                raise APIError("Only the owner can encrypt this note", 403)
            for v in note.versions:
                db.session.delete(v)
            note.share_id = None
            if not is_new:
                revoke_all_collaborators(note, now)
        note.encrypted = enc
    new_title = str(data.get("title") or "")[:255] if "title" in data else note.title
    new_content = str(data.get("content") or "") if "content" in data else note.content
    content_changed = new_content != note.content
    if not is_new and (new_title != note.title or content_changed):
        snapshot(note, now)
    note.title = new_title
    note.content = new_content
    if content_changed or is_new or "encrypted" in data:
        refresh_ocr_text(note)
    if "pinned" in data:
        note.pinned = bool(data.get("pinned"))
    if "tags" in data:
        note.tags = clean_tags(data.get("tags"))
    if "folder" in data or note.folder:
        # Folders are now labels. Old clients may still send one: keep it as a tag.
        incoming = clean_folder(data.get("folder")) if "folder" in data else None
        tags = note.tags
        for f in (note.folder, incoming):
            tags = fold_folder(tags, f)
        note.tags = tags
        note.folder = None
    if "reminder_at" in data:
        new_rem = parse_dt(data.get("reminder_at"), "reminder_at")
        if new_rem != note.reminder_at:
            note.reminder_at = new_rem
            note.reminder_sent_at = None
    if "deleted" in data:
        if data.get("deleted"):
            note.deleted_at = note.deleted_at or parse_dt(data.get("deleted_at"), "deleted_at") or now
        else:
            note.deleted_at = None
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    note.updated_at = min(client_updated, now) if client_updated else now
    _touch(note, now)


# ---- notes -----------------------------------------------------------------

@bp.get("/notes")
@login_required
def list_notes(user):
    now = utcnow()
    since = parse_dt(request.args.get("since"), "since")
    q = _accessible_query(user)
    revoked = []
    if since:
        q = q.filter(Note.synced_at > since)
        revoked = [r.note_id for r in AccessRevocation.query.filter(
            AccessRevocation.user_id == user.id, AccessRevocation.created_at > since).all()]
    else:
        include_deleted = request.args.get("include_deleted", "false").lower() in ("1", "true")
        if not include_deleted:
            q = q.filter(Note.deleted_at.is_(None))
    if request.args.get("tag"):
        q = q.filter(Note.tags_json.like(f'%{_json_str(request.args["tag"])}%'))
    if request.args.get("folder"):
        q = q.filter(Note.tags_json.like(f'%{_json_str(request.args["folder"])}%'))
    for flag in ("archived", "is_template"):
        if flag in request.args:
            q = q.filter(getattr(Note, flag).is_(request.args[flag].lower() in ("1", "true")))
    if request.args.get("q"):
        for term in request.args["q"].split()[:10]:
            like = "%" + term.replace("%", r"\%").replace("_", r"\_") + "%"
            q = q.filter(Note.encrypted.is_(None), db.or_(
                Note.title.ilike(like, escape="\\"), Note.content.ilike(like, escape="\\"),
                Note.tags_json.ilike(like, escape="\\"), Note.ocr_text.ilike(like, escape="\\")))
    notes = prefetch_notes(q.order_by(Note.pinned.desc(), Note.updated_at.desc()).all(), user)
    out = [n.to_dict() for n in notes]
    seen = {n["id"] for n in out}
    for nid in dict.fromkeys(revoked):
        if nid in seen:
            continue
        n = db.session.get(Note, nid)
        if n is None or n.permission_for(user) is None:
            out.append({"id": nid, "deleted": True, "purged": True, "revoked": True, "title": "",
                        "content": "", "tags": [], "permission": None})
    return jsonify({"notes": out, "server_time": iso(now)})


def _json_str(s):
    import json
    return json.dumps(s).replace("%", r"\%")


@bp.post("/notes")
@login_required
def create_note(user):
    data = request.get_json(silent=True) or {}
    note_id = _valid_id(data["id"]) if data.get("id") else str(uuid.uuid4())
    existing = db.session.get(Note, note_id)
    if existing is not None:
        perm = existing.permission_for(user)
        if perm is None:
            raise APIError("Note id already in use", 409)
        if perm == "view":
            raise APIError("You only have view access", 403)
        return _upsert(user, existing, data)
    return _upsert(user, None, data, note_id=note_id)


@bp.get("/notes/<note_id>")
@login_required
def get_note(user, note_id):
    return jsonify(_get_note(user, note_id).to_dict())


@bp.put("/notes/<note_id>")
@login_required
def put_note(user, note_id):
    note_id = _valid_id(note_id)
    data = request.get_json(silent=True) or {}
    note = db.session.get(Note, note_id)
    if note is not None:
        note = _get_note(user, note_id, "edit")
    return _upsert(user, note, data, note_id=note_id)


@bp.patch("/notes/<note_id>")
@login_required
def patch_note(user, note_id):
    note = _get_note(user, note_id, "edit")
    return _upsert(user, note, request.get_json(silent=True) or {})


def _upsert(user, note, data, note_id=None):
    now = utcnow()
    if note is None:
        note = Note(id=note_id, user_id=user.id)
        created = parse_dt(data.get("created_at"), "created_at")
        note.created_at = min(created, now) if created else now
        note.title, note.content, note.tags_json = "", "", "[]"
        _apply(note, data, now, is_new=True)
        db.session.add(note)
        db.session.commit()
        return jsonify(note.to_dict()), 201
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    if note.purged or (client_updated and client_updated < note.updated_at):
        # Server copy is newer (or permanently deleted): keep it and return it.
        return jsonify(note.to_dict()), 200
    _apply(note, data, now, owner=note.user_id == user.id)
    db.session.commit()
    return jsonify(note.to_dict()), 200


@bp.delete("/notes/<note_id>")
@login_required
def delete_note(user, note_id):
    note = _get_owned(user, note_id)
    now = utcnow()
    if request.args.get("permanent", "").lower() in ("1", "true"):
        purge(note, now)
    else:
        if note.deleted_at is None:
            note.deleted_at = now
        note.updated_at = now
        _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


@bp.delete("/notes/<note_id>/permanent")
@login_required
def delete_permanent(user, note_id):
    note = _get_owned(user, note_id)
    purge(note, utcnow())
    db.session.commit()
    return jsonify(note.to_dict())


# ---- trash -----------------------------------------------------------------

def _trash_query(user):
    return Note.query.filter(
        Note.user_id == user.id, Note.deleted_at.isnot(None), Note.purged.is_(False)
    )


def purge_expired_trash(now=None):
    now = now or utcnow()
    cutoff = now - timedelta(days=current_app.config["TRASH_RETENTION_DAYS"])
    expired = Note.query.filter(
        Note.deleted_at.isnot(None), Note.deleted_at < cutoff, Note.purged.is_(False)
    ).all()
    for note in expired:
        purge(note, now)
    if expired:
        db.session.commit()
    return len(expired)


@bp.get("/trash")
@login_required
def list_trash(user):
    notes = prefetch_notes(_trash_query(user).order_by(Note.deleted_at.desc()).all(), user)
    days = current_app.config["TRASH_RETENTION_DAYS"]
    out = []
    for n in notes:
        d = n.to_dict()
        d["purge_at"] = iso(n.deleted_at + timedelta(days=days))
        out.append(d)
    return jsonify({"notes": out, "retention_days": days})


@bp.delete("/trash")
@login_required
def empty_trash(user):
    now = utcnow()
    notes = _trash_query(user).all()
    for n in notes:
        purge(n, now)
    db.session.commit()
    return jsonify({"purged": len(notes)})


@bp.post("/notes/<note_id>/restore")
@login_required
def restore_note(user, note_id):
    note = _get_owned(user, note_id)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    now = utcnow()
    note.deleted_at = None
    note.updated_at = now
    _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


# ---- versions --------------------------------------------------------------

@bp.get("/notes/<note_id>/versions")
@login_required
def list_versions(user, note_id):
    note = _get_note(user, note_id)
    return jsonify({"versions": [v.to_dict() for v in note.versions.all()]})


def _get_version(note, version_id):
    v = db.session.get(NoteVersion, version_id)
    if v is None or v.note_id != note.id:
        raise APIError("Version not found", 404)
    return v


@bp.get("/notes/<note_id>/versions/<int:version_id>")
@login_required
def get_version(user, note_id, version_id):
    note = _get_note(user, note_id)
    return jsonify(_get_version(note, version_id).to_dict())


@bp.post("/notes/<note_id>/versions/<int:version_id>/restore")
@login_required
def restore_version(user, note_id, version_id):
    note = _get_note(user, note_id, "edit")
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    v = _get_version(note, version_id)
    now = utcnow()
    snapshot(note, now, force=True)
    note.title, note.content = v.title, v.content
    note.updated_at = now
    _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


# ---- sharing ---------------------------------------------------------------

def _share_url(share_id):
    return f"{current_app.config['FRONTEND_URL']}/s/{share_id}"


@bp.post("/notes/<note_id>/share")
@login_required
def share_note(user, note_id):
    note = _get_owned(user, note_id)
    if note.deleted_at is not None:
        raise APIError("Cannot share a deleted note", 400)
    if note.encrypted:
        raise APIError("Encrypted notes cannot be shared publicly", 409)
    now = utcnow()
    if not note.share_id:
        note.share_id = new_share_id()
        _touch(note, now)
        db.session.commit()
    return jsonify({"share_id": note.share_id, "url": _share_url(note.share_id), "note": note.to_dict()})


@bp.delete("/notes/<note_id>/share")
@login_required
def unshare_note(user, note_id):
    note = _get_owned(user, note_id)
    if note.share_id:
        note.share_id = None
        _touch(note, utcnow())
        db.session.commit()
    return jsonify(note.to_dict())


@bp.get("/shared/<share_id>")
def get_shared(share_id):
    note = Note.query.filter_by(share_id=share_id).first()
    if note is None or note.deleted_at is not None or note.encrypted or not note.user.is_active:
        raise APIError("Shared note not found", 404)
    return jsonify({
        "title": note.title,
        "content": note.content,
        "tags": note.tags,
        "updated_at": iso(note.updated_at),
        "author_name": note.user.display_name or note.user.username,
        "author": note.user.display_name or note.user.username,
    })


# ---- tags & folders --------------------------------------------------------

def _live_notes(user):
    return Note.query.filter(Note.user_id == user.id, Note.deleted_at.is_(None)).all()


@bp.get("/tags")
@bp.get("/folders")
@login_required
def list_tags(user):
    tags, folders = {}, {}
    for n in _live_notes(user):
        for t in n.tags:
            tags[t] = tags.get(t, 0) + 1
    return jsonify({
        "tags": [{"name": k, "count": v} for k, v in sorted(tags.items(), key=lambda x: x[0].lower())],
        "folders": [{"name": k, "count": v} for k, v in sorted(folders.items(), key=lambda x: x[0].lower())],
    })


def _all_user_notes(user):
    return Note.query.filter(Note.user_id == user.id, Note.purged.is_(False)).all()


@bp.post("/tags/rename")
@bp.post("/folders/rename")
@login_required
def rename_tag(user):
    """Rename a label (case-insensitive). Nested labels ("old/child") are renamed too."""
    data = request.get_json(silent=True) or {}
    old = (data.get("from") or "").strip()
    new = clean_tags([data.get("to") or ""])
    if not old or not new:
        raise APIError("Both 'from' and 'to' are required")
    new = new[0]
    lo = old.lower()
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        tags = []
        for t in n.tags:
            if t.lower() == lo:
                t = new
            elif t.lower().startswith(lo + "/"):
                t = (new + t[len(old):])[:64]
            tags.append(t)
        tags = clean_tags(tags)
        if tags != n.tags:
            n.tags = tags
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


@bp.delete("/tags/<path:name>")
@bp.delete("/folders/<path:name>")
@login_required
def delete_tag(user, name):
    """Remove a label from all notes (case-insensitive). ?recursive=true also removes "name/..." labels."""
    lo = name.strip().lower()
    recursive = request.args.get("recursive", "").lower() in ("1", "true")
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        tags = [t for t in n.tags if t.lower() != lo and not (recursive and t.lower().startswith(lo + "/"))]
        if tags != n.tags:
            n.tags = tags
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


# ---- collaboration ---------------------------------------------------------

@bp.get("/notes/<note_id>/collaborators")
@login_required
def list_collaborators(user, note_id):
    note = _get_note(user, note_id)
    owner = note.user
    return jsonify({
        "owner": {"user_id": owner.id, "username": owner.username, "display_name": owner.display_name},
        "collaborators": [c.to_dict() for c in note.collaborators.order_by(NoteCollaborator.created_at).all()],
    })


@bp.post("/notes/<note_id>/collaborators")
@login_required
def add_collaborator(user, note_id):
    note = _get_owned(user, note_id)
    if note.deleted_at is not None:
        raise APIError("Cannot share a deleted note", 400)
    if note.encrypted:
        raise APIError("Encrypted notes cannot have collaborators", 409)
    data = request.get_json(silent=True) or {}
    perm = data.get("permission", "edit")
    if perm not in ("edit", "view"):
        raise APIError("permission must be 'edit' or 'view'")
    username = (data.get("username") or "").strip()
    other = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if other is None or not other.is_active:
        raise APIError("User not found", 404)
    if other.id == user.id:
        raise APIError("You already own this note", 400)
    now = utcnow()
    c = note.collaborators.filter_by(user_id=other.id).first()
    status = 200
    if c is None:
        c = NoteCollaborator(note_id=note.id, user_id=other.id, permission=perm, created_at=now)
        db.session.add(c)
        status = 201
    else:
        c.permission = perm
    _touch(note, now)
    db.session.commit()
    return jsonify(c.to_dict()), status


@bp.delete("/notes/<note_id>/collaborators/<int:user_id>")
@login_required
def remove_collaborator(user, note_id, user_id):
    note = _get_note(user, note_id)
    if note.user_id != user.id and user_id != user.id:
        raise APIError("Only the owner can remove other collaborators", 403)
    c = note.collaborators.filter_by(user_id=user_id).first()
    if c is None:
        raise APIError("Collaborator not found", 404)
    now = utcnow()
    db.session.delete(c)
    db.session.add(AccessRevocation(note_id=note.id, user_id=user_id, created_at=now))
    NotePresence.query.filter_by(note_id=note.id, user_id=user_id).delete()
    _touch(note, now)
    db.session.commit()
    return jsonify({"ok": True})


PRESENCE_WINDOW = 10


@bp.post("/notes/<note_id>/presence")
@login_required
def presence(user, note_id):
    from datetime import timedelta

    note = _get_note(user, note_id)
    now = utcnow()
    p = db.session.get(NotePresence, (note.id, user.id))
    if p is None:
        db.session.add(NotePresence(note_id=note.id, user_id=user.id, last_seen=now))
    else:
        p.last_seen = now
    cutoff = now - timedelta(seconds=PRESENCE_WINDOW)
    NotePresence.query.filter(NotePresence.last_seen < now - timedelta(minutes=10)).delete()
    db.session.commit()
    rows = NotePresence.query.filter(
        NotePresence.note_id == note.id, NotePresence.user_id != user.id, NotePresence.last_seen >= cutoff
    ).all()
    editors = []
    for r in rows:
        u = db.session.get(User, r.user_id)
        if u:
            editors.append({"user_id": u.id, "username": u.username, "display_name": u.display_name or u.username})
    return jsonify({"note": note.to_dict(), "editors": editors, "server_time": iso(now)})


@bp.delete("/notes/<note_id>/presence")
@login_required
def leave_presence(user, note_id):
    NotePresence.query.filter_by(note_id=_valid_id(note_id), user_id=user.id).delete()
    db.session.commit()
    return jsonify({"ok": True})


# ---- bulk actions ----------------------------------------------------------

BULK_ACTIONS = {
    "archive": "edit", "unarchive": "edit", "pin": "edit", "unpin": "edit", "color": "edit",
    "add_tags": "edit", "remove_tags": "edit", "set_folder": "edit",
    "delete": "owner", "restore": "owner", "purge": "owner",
}


@bp.post("/notes/bulk")
@login_required
def bulk(user):
    data = request.get_json(silent=True) or {}
    ids, action, value = data.get("ids"), data.get("action"), data.get("value")
    if not isinstance(ids, list) or not ids:
        raise APIError("ids must be a non-empty array")
    if len(ids) > 500:
        raise APIError("At most 500 notes per request")
    if action not in BULK_ACTIONS:
        raise APIError("Unknown action. Use one of: " + ", ".join(BULK_ACTIONS))
    if action in ("add_tags", "remove_tags"):
        value = clean_tags(value if isinstance(value, list) else [value] if isinstance(value, str) else None)
    if action == "set_folder":
        value = clean_folder(value)
    if action == "color" and value is not None and not isinstance(value, str):
        raise APIError("value must be a colour string or null")
    now = utcnow()
    updated, errors = [], []
    for raw in ids:
        try:
            note = _get_note(user, raw, BULK_ACTIONS[action])
            if note.purged:
                raise APIError("Note was permanently deleted", 410)
            if action in ("archive", "unarchive"):
                note.archived = action == "archive"
            elif action in ("pin", "unpin"):
                note.pinned = action == "pin"
            elif action == "color":
                note.color = (value or "").strip()[:COLORS_MAX] or None
            elif action == "add_tags":
                note.tags = clean_tags(note.tags + value)
            elif action == "remove_tags":
                drop = {v.lower() for v in value}
                note.tags = [t for t in note.tags if t.lower() not in drop]
            elif action == "set_folder":
                note.tags = fold_folder(note.tags, value)
                note.folder = None
            elif action == "delete":
                note.deleted_at = note.deleted_at or now
            elif action == "restore":
                note.deleted_at = None
            elif action == "purge":
                purge(note, now)
            note.updated_at = now
            _touch(note, now)
            updated.append(note)
        except APIError as e:
            errors.append({"id": str(raw), "error": e.message, "status": e.status})
    db.session.commit()
    return jsonify({"notes": [n.to_dict() for n in prefetch_notes(updated, user)], "errors": errors})


# ---- links & backlinks -----------------------------------------------------

def _live_accessible(user):
    return _accessible_query(user).filter(Note.deleted_at.is_(None), Note.encrypted.is_(None))


@bp.get("/notes/<note_id>/backlinks")
@login_required
def backlinks(user, note_id):
    note = _get_note(user, note_id)
    pats = ["%[[" + note.id + "%"]
    if note.title and not note.encrypted:
        pats.append("%[[" + note.title.replace("%", r"\%").replace("_", r"\_") + "%")
    q = _live_accessible(user).filter(Note.id != note.id, db.or_(*[Note.content.ilike(p, escape="\\") for p in pats]))
    out = []
    targets = {note.id.lower(), (note.title or "").strip().lower()} - {""}
    for n in q.order_by(Note.updated_at.desc()).limit(200).all():
        links = {m.strip().lower() for m in WIKI_LINK.findall(n.content or "")}
        if links & targets:
            out.append({"id": n.id, "title": n.title, "updated_at": iso(n.updated_at)})
    return jsonify({"notes": out})


@bp.get("/notes/resolve")
@login_required
def resolve(user):
    title = (request.args.get("title") or "").strip()
    if not title:
        raise APIError("title is required")
    try:
        nid = str(uuid.UUID(title))
        n = db.session.get(Note, nid)
        if n and n.permission_for(user) and n.deleted_at is None:
            return jsonify(n.to_dict())
    except ValueError:
        pass
    n = _live_accessible(user).filter(db.func.lower(Note.title) == title.lower()) \
        .order_by(Note.updated_at.desc()).first()
    if n is None:
        raise APIError("No note with that title", 404)
    return jsonify(n.to_dict())


# ---- calendar --------------------------------------------------------------

@bp.get("/calendar")
@login_required
def calendar(user):
    now = utcnow()
    start = parse_dt(request.args.get("from"), "from") or (now - timedelta(days=31))
    end = parse_dt(request.args.get("to"), "to") or (now + timedelta(days=31))
    if end < start:
        raise APIError("'to' must be after 'from'")
    if end - start > timedelta(days=400):
        raise APIError("Range is limited to 400 days")
    base = _accessible_query(user).filter(Note.deleted_at.is_(None))
    reminders = prefetch_notes(base.filter(Note.reminder_at >= start, Note.reminder_at <= end)
                               .order_by(Note.reminder_at).all(), user)
    notes = base.filter(db.or_(Note.created_at.between(start, end), Note.updated_at.between(start, end))) \
        .order_by(Note.updated_at.desc()).limit(1000).all()
    prefetch_notes(notes, user)
    return jsonify({
        "from": iso(start), "to": iso(end),
        "reminders": [n.to_dict() for n in reminders],
        "notes": [n.to_dict() for n in notes],
    })
