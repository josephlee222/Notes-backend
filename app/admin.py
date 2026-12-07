from flask import Blueprint, jsonify, request

from .extensions import db
from .models import User
from .utils import (APIError, admin_required, default_quota, delete_user_files, parse_quota,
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
    return jsonify({"users": [u.to_dict(with_stats=True) for u in users]})


@bp.post("/users")
@admin_required
def create_user(admin):
    data = request.get_json(silent=True) or {}
    username = validate_username(data.get("username"))
    password = validate_password(data.get("password"))
    if User.query.filter(db.func.lower(User.username) == username.lower()).first():
        raise APIError("Username already taken", 409)
    user = User(
        username=username,
        display_name=(data.get("display_name") or None),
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
        if clash:
            raise APIError("Username already taken", 409)
        user.username = username
    if "display_name" in data:
        user.display_name = (data.get("display_name") or "").strip() or None
    if data.get("password"):
        user.set_password(validate_password(data["password"]))
    demoting = ("is_admin" in data and not data["is_admin"]) or ("is_active" in data and not data["is_active"])
    if demoting and user.is_admin and _other_admins(user) == 0:
        raise APIError("Cannot remove the last active admin", 400)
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
    delete_user_files(user)
    db.session.delete(user)
    db.session.commit()
    return jsonify({"ok": True})
