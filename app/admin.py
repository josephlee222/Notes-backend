from flask import Blueprint, jsonify, request

from .accounts import delete_account
from .extensions import db
from datetime import timedelta

from .models import Image, Note, TemplateListing, User, iso, utcnow
from .push import drop_subscriptions
from .utils import (NAME_MAX, APIError, admin_required, default_quota, find_user, parse_quota, text_field,
                    validate_password, validate_username)

bp = Blueprint("admin", __name__, url_prefix="/api/admin")


def _get_user(user_id):
    user = db.session.get(User, user_id)
    if user is None:
        raise APIError("User not found", 404)
    return user


def _other_admins(user):
    return User.query.filter(User.is_admin.is_(True), User.is_active.is_(True), User.id != user.id).count()


@bp.get("/users")
@admin_required
def list_users(admin):
    users = User.query.order_by(User.created_at.asc()).all()
    notes = dict(db.session.query(Note.user_id, db.func.count()).filter(Note.deleted_at.is_(None))
                 .group_by(Note.user_id).all())
    storage = dict(db.session.query(Image.user_id, db.func.sum(Image.size)).group_by(Image.user_id).all())
    out = []
    for u in users:
        u._storage_used = storage.get(u.id) or 0
        d = u.to_dict()
        d["note_count"] = notes.get(u.id, 0)
        d["storage_quota_mb"] = None if u.storage_quota is None else round(u.storage_quota / (1024 * 1024), 2)
        out.append(d)
    return jsonify({"users": out})


@bp.post("/users")
@admin_required
def create_user(admin):
    data = request.get_json(silent=True) or {}
    username = validate_username(data.get("username"))
    password = validate_password(data.get("password"))
    if find_user(username):
        raise APIError("Username already taken", 409)
    user = User(
        username=username,
        display_name=text_field(data, "display_name", NAME_MAX) or None,
        is_admin=bool(data.get("is_admin", False)),
        is_active=bool(data.get("is_active", True)),
    )
    present, quota = parse_quota(data)
    user.storage_quota = quota if present else default_quota()
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return jsonify(user.to_dict(with_stats=True)), 201


@bp.get("/users/<int:user_id>")
@admin_required
def get_user(admin, user_id):
    return jsonify(_get_user(user_id).to_dict(with_stats=True))


@bp.patch("/users/<int:user_id>")
@admin_required
def update_user(admin, user_id):
    user = _get_user(user_id)
    data = request.get_json(silent=True) or {}
    if "username" in data:
        username = validate_username(data["username"])
        clash = User.query.filter(db.func.lower(User.username) == username.lower(), User.id != user.id).first()
        if clash and username != user.username:
            raise APIError("Username already taken", 409)
        user.username = username
    if "display_name" in data:
        user.display_name = text_field(data, "display_name", NAME_MAX) or None
    if data.get("password"):
        user.set_password(validate_password(data["password"]))
        user.token_version = (user.token_version or 0) + 1  # sign the user out everywhere
        drop_subscriptions(user.id)
    demoting = ("is_admin" in data and not data["is_admin"]) or ("is_active" in data and not data["is_active"])
    if demoting and user.is_admin and _other_admins(user) == 0:
        raise APIError("Cannot remove the last active admin", 400)
    if demoting and user.id == admin.id:  # nobody shuts themselves out by accident, whoever else is an admin
        raise APIError("You cannot take away your own admin rights or disable your own account", 400)
    if "is_admin" in data:
        user.is_admin = bool(data["is_admin"])
    if "is_active" in data:
        user.is_active = bool(data["is_active"])
    present, quota = parse_quota(data)
    if present:
        user.storage_quota = quota
    db.session.commit()
    return jsonify(user.to_dict(with_stats=True))


@bp.delete("/users/<int:user_id>")
@admin_required
def delete_user(admin, user_id):
    user = _get_user(user_id)
    if user.id == admin.id:
        raise APIError("You cannot delete your own account", 400)
    if user.is_admin and _other_admins(user) == 0:
        raise APIError("Cannot delete the last active admin", 400)
    delete_account(user)
    return jsonify({"ok": True})


def _by_day(rows, days, now):
    counts = {}
    for (dt,) in rows:
        key = dt.date().isoformat()
        counts[key] = counts.get(key, 0) + 1
    start = (now - timedelta(days=days - 1)).date()
    return [{"date": (start + timedelta(days=i)).isoformat(),
             "count": counts.get((start + timedelta(days=i)).isoformat(), 0)} for i in range(days)]


def _activity(limit, offset):
    """Merged, newest-first feed of signups, note creations/deletions and uploads."""
    n = limit + offset
    events = []
    for u in User.query.order_by(User.created_at.desc()).limit(n):
        events.append({"type": "signup", "username": u.username, "at": u.created_at, "detail": "Account created"})
    for note in Note.query.filter(Note.purged.is_(False)).order_by(Note.created_at.desc()).limit(n):
        # Note titles are their owners' private text, so the feed says only what happened.
        events.append({"type": "note_created", "username": note.user.username, "at": note.created_at,
                       "detail": "Note created"})
    for note in Note.query.filter(Note.deleted_at.isnot(None)).order_by(Note.deleted_at.desc()).limit(n):
        events.append({"type": "note_deleted", "username": note.user.username, "at": note.deleted_at,
                       "detail": "Note moved to trash"})
    for i in Image.query.order_by(Image.created_at.desc()).limit(n):
        events.append({"type": "upload", "username": i.user.username, "at": i.created_at,
                       "detail": "File uploaded"})
    for t in TemplateListing.query.order_by(TemplateListing.created_at.desc()).limit(n):
        events.append({"type": "template_published", "username": t.author.username, "at": t.created_at,
                       "detail": t.title})
    events.sort(key=lambda e: e["at"], reverse=True)
    page = events[offset:offset + limit]
    for e in page:
        e["at"] = iso(e["at"])
    return page


def _activity_total():
    return (User.query.count() + Note.query.filter(Note.purged.is_(False)).count()
            + Note.query.filter(Note.deleted_at.isnot(None)).count() + Image.query.count()
            + TemplateListing.query.count())


@bp.get("/activity")
@admin_required
def activity(admin):
    try:
        limit = min(100, max(1, int(request.args.get("limit", 20))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        raise APIError("limit and offset must be integers")
    total = _activity_total()
    items = _activity(limit, offset)
    return jsonify({"activity": items, "total": total, "limit": limit, "offset": offset,
                    "has_more": offset + len(items) < total})


@bp.get("/stats")
@admin_required
def stats(admin):
    now = utcnow()
    since30 = (now - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
    live = Note.query.filter(Note.deleted_at.is_(None))
    signups = db.session.query(User.created_at).filter(User.created_at >= since30).all()
    created = db.session.query(Note.created_at).filter(Note.created_at >= since30, Note.purged.is_(False)).all()

    events = _activity(20, 0)
    return jsonify({
        "users_total": User.query.count(),
        "users_admin": User.query.filter(User.is_admin.is_(True)).count(),
        "users_disabled": User.query.filter(User.is_active.is_(False)).count(),
        "users_active_7d": User.query.filter(User.last_seen_at >= now - timedelta(days=7)).count(),
        "notes_total": live.count(),
        "notes_archived": live.filter(Note.archived.is_(True)).count(),
        "notes_in_trash": Note.query.filter(Note.deleted_at.isnot(None), Note.purged.is_(False)).count(),
        "notes_shared": Note.query.filter(Note.share_id.isnot(None)).count(),
        "uploads_total": Image.query.count(),
        "listings_total": TemplateListing.query.count(),
        "templates_published": TemplateListing.query.filter(TemplateListing.hidden.is_(False)).count(),
        "storage_used_total": db.session.query(db.func.coalesce(db.func.sum(Image.size), 0)).scalar(),
        "signups_by_day": _by_day(signups, 30, now),
        "notes_by_day": _by_day(created, 30, now),
        "recent_activity": events,
    })


@bp.post("/clean-text")
@admin_required
def clean_text(admin):
    """Take the editor's old character codes out of all stored notes ("apply": true), or only count them. Answers with
    numbers, never with text. Works for 20 seconds at most: "more" means that asking again goes on with the rest."""
    from .services import clean_notes

    apply = (request.get_json(silent=True) or {}).get("apply", False)
    if not isinstance(apply, bool):
        raise APIError("apply must be true or false")
    return jsonify(clean_notes.run(apply, seconds=20))
