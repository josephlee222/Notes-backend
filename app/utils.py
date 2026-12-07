from datetime import datetime, timezone
from functools import wraps

import os

from datetime import timedelta

from flask import current_app, g, jsonify
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request

from .extensions import db
from .models import User


class APIError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def error(message, status):
    return jsonify({"error": message}), status


def parse_dt(value, field="timestamp"):
    """Parse an ISO8601 string to a naive UTC datetime."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise APIError(f"Invalid {field}")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise APIError(f"Invalid {field}")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def current_user():
    uid = get_jwt_identity()
    user = db.session.get(User, int(uid)) if uid is not None else None
    if user is None:
        raise APIError("User not found", 401)
    if not user.is_active:
        raise APIError("Account disabled", 403)
    g.user = user
    from .models import utcnow
    now = utcnow()
    if user.last_seen_at is None or now - user.last_seen_at > timedelta(minutes=5):
        user.last_seen_at = now
        db.session.commit()
    return user


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request()
        return fn(current_user(), *args, **kwargs)

    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request()
        user = current_user()
        if not user.is_admin:
            raise APIError("Admin access required", 403)
        return fn(user, *args, **kwargs)

    return wrapper


def validate_username(username):
    if not isinstance(username, str):
        raise APIError("Username is required")
    username = username.strip()
    if not (3 <= len(username) <= 64):
        raise APIError("Username must be 3-64 characters")
    if not all(c.isalnum() or c in "._-" for c in username):
        raise APIError("Username may only contain letters, numbers, '.', '_' and '-'")
    return username


def validate_password(password):
    if not isinstance(password, str) or len(password) < 6:
        raise APIError("Password must be at least 6 characters")
    if len(password) > 256:
        raise APIError("Password is too long")
    return password


def default_quota():
    mb = current_app.config.get("DEFAULT_STORAGE_QUOTA_MB") or 0
    return int(mb * 1024 * 1024) if mb > 0 else None


def parse_quota(data):
    """Return (present, bytes_or_None) from storage_quota (bytes) or storage_quota_mb."""
    if "storage_quota" in data:
        v = data["storage_quota"]
        if v is None:
            return True, None
        if not isinstance(v, (int, float)) or v < 0:
            raise APIError("storage_quota must be a non-negative number of bytes or null")
        return True, int(v)
    if "storage_quota_mb" in data:
        v = data["storage_quota_mb"]
        if v is None:
            return True, None
        if not isinstance(v, (int, float)) or v < 0:
            raise APIError("storage_quota_mb must be a non-negative number or null")
        return True, int(v * 1024 * 1024)
    return False, None


def delete_user_files(user):
    folder = current_app.config["UPLOAD_FOLDER"]
    for img in user.images:
        path = os.path.join(folder, img.filename)
        if os.path.exists(path):
            os.remove(path)
