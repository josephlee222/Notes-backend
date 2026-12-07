from datetime import datetime, timezone
from functools import wraps

from flask import jsonify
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
