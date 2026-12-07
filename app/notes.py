import uuid

from flask import Blueprint, jsonify, request

from .extensions import db
from .models import Note, iso, utcnow
from .utils import APIError, login_required, parse_dt

bp = Blueprint("notes", __name__, url_prefix="/api/notes")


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


def _apply(note, data, now):
    if "title" in data:
        note.title = str(data.get("title") or "")[:255]
    if "content" in data:
        note.content = str(data.get("content") or "")
    if "pinned" in data:
        note.pinned = bool(data.get("pinned"))
    if "deleted" in data:
        if data.get("deleted"):
            note.deleted_at = note.deleted_at or parse_dt(data.get("deleted_at"), "deleted_at") or now
        else:
            note.deleted_at = None
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    note.updated_at = min(client_updated, now) if client_updated else now
    note.synced_at = now


@bp.get("")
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
    notes = q.order_by(Note.pinned.desc(), Note.updated_at.desc()).all()
    return jsonify({"notes": [n.to_dict() for n in notes], "server_time": iso(now)})


@bp.post("")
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


@bp.get("/<note_id>")
@login_required
def get_note(user, note_id):
    return jsonify(_get_owned(user, note_id).to_dict())


@bp.put("/<note_id>")
@login_required
def put_note(user, note_id):
    note_id = _valid_id(note_id)
    data = request.get_json(silent=True) or {}
    note = db.session.get(Note, note_id)
    if note is not None and note.user_id != user.id:
        raise APIError("Note not found", 404)
    return _upsert(user, note, data, note_id=note_id)


@bp.patch("/<note_id>")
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
        _apply(note, data, now)
        db.session.add(note)
        db.session.commit()
        return jsonify(note.to_dict()), 201
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    if client_updated and client_updated < note.updated_at:
        # Server copy is newer: keep it (last-write-wins) and return it.
        return jsonify(note.to_dict()), 200
    _apply(note, data, now)
    db.session.commit()
    return jsonify(note.to_dict()), 200


@bp.delete("/<note_id>")
@login_required
def delete_note(user, note_id):
    note = _get_owned(user, note_id)
    now = utcnow()
    if note.deleted_at is None:
        note.deleted_at = now
    note.updated_at = now
    note.synced_at = now
    db.session.commit()
    return jsonify(note.to_dict())
