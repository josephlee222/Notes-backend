import uuid
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from .extensions import db
from .models import Note, NoteVersion, iso, new_share_id, utcnow
from .utils import APIError, login_required, parse_dt

bp = Blueprint("notes", __name__, url_prefix="/api")

MAX_TAGS = 50


def _valid_id(note_id):
    try:
        return str(uuid.UUID(str(note_id)))
    except ValueError:
        raise APIError("Note id must be a UUID")


def _get_owned(user, note_id):
    note = db.session.get(Note, _valid_id(note_id))
    if note is None or note.user_id != user.id:
        raise APIError("Note not found", 404)
    return note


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
        if t and t not in out:
            out.append(t)
    return out[:MAX_TAGS]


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
    if not (note.title or note.content):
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
    for v in note.versions:
        db.session.delete(v)
    note.updated_at = now
    _touch(note, now)


def _apply(note, data, now, is_new=False):
    if note.purged:
        return
    new_title = str(data.get("title") or "")[:255] if "title" in data else note.title
    new_content = str(data.get("content") or "") if "content" in data else note.content
    if not is_new and (new_title != note.title or new_content != note.content):
        snapshot(note, now)
    note.title = new_title
    note.content = new_content
    if "pinned" in data:
        note.pinned = bool(data.get("pinned"))
    if "tags" in data:
        note.tags = clean_tags(data.get("tags"))
    if "folder" in data:
        note.folder = clean_folder(data.get("folder"))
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
    q = Note.query.filter_by(user_id=user.id)
    if since:
        q = q.filter(Note.synced_at > since)
    else:
        include_deleted = request.args.get("include_deleted", "false").lower() in ("1", "true")
        if not include_deleted:
            q = q.filter(Note.deleted_at.is_(None))
    if request.args.get("tag"):
        q = q.filter(Note.tags_json.like(f'%{_json_str(request.args["tag"])}%'))
    if request.args.get("folder"):
        q = q.filter(Note.folder == request.args["folder"])
    notes = q.order_by(Note.pinned.desc(), Note.updated_at.desc()).all()
    return jsonify({"notes": [n.to_dict() for n in notes], "server_time": iso(now)})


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
        if existing.user_id != user.id:
            raise APIError("Note id already in use", 409)
        return _upsert(user, existing, data)
    return _upsert(user, None, data, note_id=note_id)


@bp.get("/notes/<note_id>")
@login_required
def get_note(user, note_id):
    return jsonify(_get_owned(user, note_id).to_dict())


@bp.put("/notes/<note_id>")
@login_required
def put_note(user, note_id):
    note_id = _valid_id(note_id)
    data = request.get_json(silent=True) or {}
    note = db.session.get(Note, note_id)
    if note is not None and note.user_id != user.id:
        raise APIError("Note not found", 404)
    return _upsert(user, note, data, note_id=note_id)


@bp.patch("/notes/<note_id>")
@login_required
def patch_note(user, note_id):
    note = _get_owned(user, note_id)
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
    _apply(note, data, now)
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
    notes = _trash_query(user).order_by(Note.deleted_at.desc()).all()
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
    note = _get_owned(user, note_id)
    return jsonify({"versions": [v.to_dict() for v in note.versions.all()]})


def _get_version(note, version_id):
    v = db.session.get(NoteVersion, version_id)
    if v is None or v.note_id != note.id:
        raise APIError("Version not found", 404)
    return v


@bp.get("/notes/<note_id>/versions/<int:version_id>")
@login_required
def get_version(user, note_id, version_id):
    note = _get_owned(user, note_id)
    return jsonify(_get_version(note, version_id).to_dict())


@bp.post("/notes/<note_id>/versions/<int:version_id>/restore")
@login_required
def restore_version(user, note_id, version_id):
    note = _get_owned(user, note_id)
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
    if note is None or note.deleted_at is not None or not note.user.is_active:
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
        if n.folder:
            folders[n.folder] = folders.get(n.folder, 0) + 1
    return jsonify({
        "tags": [{"name": k, "count": v} for k, v in sorted(tags.items(), key=lambda x: x[0].lower())],
        "folders": [{"name": k, "count": v} for k, v in sorted(folders.items(), key=lambda x: x[0].lower())],
    })


def _all_user_notes(user):
    return Note.query.filter(Note.user_id == user.id, Note.purged.is_(False)).all()


@bp.post("/tags/rename")
@login_required
def rename_tag(user):
    data = request.get_json(silent=True) or {}
    old = (data.get("from") or "").strip()
    new = clean_tags([data.get("to") or ""])
    if not old or not new:
        raise APIError("Both 'from' and 'to' are required")
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        if old in n.tags:
            tags = [new[0] if t == old else t for t in n.tags]
            n.tags = list(dict.fromkeys(tags))
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


@bp.delete("/tags/<path:name>")
@login_required
def delete_tag(user, name):
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        if name in n.tags:
            n.tags = [t for t in n.tags if t != name]
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


@bp.post("/folders/rename")
@login_required
def rename_folder(user):
    data = request.get_json(silent=True) or {}
    old = (data.get("from") or "").strip()
    new = clean_folder(data.get("to"))
    if not old or not new:
        raise APIError("Both 'from' and 'to' are required")
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        if n.folder == old:
            n.folder = new
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


@bp.delete("/folders/<path:name>")
@login_required
def delete_folder(user, name):
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        if n.folder == name:
            n.folder = None
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})
