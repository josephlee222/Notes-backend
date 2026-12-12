from datetime import datetime, timezone
from functools import wraps

import os

from datetime import timedelta

from flask import current_app, g, jsonify, request
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request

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
    if get_jwt().get("tv", 0) != (user.token_version or 0):
        raise APIError("Session expired, please sign in again", 401)
    g.user = user
    from .models import utcnow
    now = utcnow()
    if user.last_seen_at is None or now - user.last_seen_at > timedelta(minutes=5):
        user.last_seen_at = now
        db.session.commit()
    return user


def user_from_token(token):
    """The active user a login token belongs to, or None (bad, expired or revoked token, disabled user).
    For callers without a request, such as the WebSocket server."""
    from flask_jwt_extended import decode_token
    try:
        claims = decode_token(token)
    except Exception:  # noqa: BLE001 - any invalid or expired token
        return None
    uid = claims.get("sub")
    user = db.session.get(User, int(uid)) if uid is not None and str(uid).isdigit() else None
    if user is None or not user.is_active or claims.get("tv", 0) != (user.token_version or 0):
        return None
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
    """Remove a user's uploaded files and their resized copies from disk (the rows go with the user)."""
    from .thumbs import remove_all
    folder = current_app.config["UPLOAD_FOLDER"]
    for img in user.images:
        path = os.path.join(folder, img.filename)
        if os.path.exists(path):
            os.remove(path)
        remove_all(img)


def client_ip():
    """Real visitor IP. Behind Cloudflare the TCP peer is a Cloudflare edge, so prefer CF-Connecting-IP."""
    if current_app.config.get("TRUST_CF_CONNECTING_IP", True):
        cf = request.headers.get("CF-Connecting-IP", "").strip()
        if cf:
            return cf[:64]
    return (request.remote_addr or "unknown")[:64]


def check_rate_limit(kind, username=None):
    """Raise 429 if this IP (or IP+username) has too many recent failures of this kind."""
    from .models import AuthAttempt, utcnow

    cfg = current_app.config
    window = timedelta(minutes=cfg["RATE_LIMIT_WINDOW_MINUTES"])
    since = utcnow() - window
    ip = client_ip()
    q = AuthAttempt.query.filter(AuthAttempt.kind == kind, AuthAttempt.created_at > since)
    per_ip = q.filter(AuthAttempt.ip == ip).count()
    limit_ip = cfg["LOGIN_MAX_PER_IP"] if kind == "login" else cfg["REGISTER_MAX_PER_IP"]
    too_many = per_ip >= limit_ip
    if not too_many and username and kind == "login":
        # Failures for a username are counted per address, so guesses from elsewhere can't lock the real
        # owner out. Many failures across all addresses (a spread-out guessing attack) block only the
        # addresses that have themselves failed for this username; one with a clean record still signs in.
        by_user = q.filter(AuthAttempt.username == username.lower()[:64])
        here = by_user.filter(AuthAttempt.ip == ip).count()
        too_many = here >= cfg["LOGIN_MAX_PER_USERNAME"] or (
            here > 0 and by_user.count() >= cfg["LOGIN_MAX_PER_USERNAME_ALL"])
    if too_many:
        oldest = q.filter(AuthAttempt.ip == ip).order_by(AuthAttempt.created_at).first()
        retry = int(((oldest.created_at + window) - utcnow()).total_seconds()) if oldest else int(window.total_seconds())
        err = APIError("Too many attempts. Please wait a few minutes and try again.", 429)
        err.retry_after = max(1, retry)
        raise err


def record_attempt(kind, username=None):
    from .models import AuthAttempt, utcnow

    db.session.add(AuthAttempt(kind=kind, ip=client_ip(), username=(username or "").lower()[:64] or None,
                               created_at=utcnow()))
    db.session.commit()


def clear_attempts(username):
    from .models import AuthAttempt

    AuthAttempt.query.filter(AuthAttempt.kind == "login", AuthAttempt.username == username.lower()[:64],
                             AuthAttempt.ip == client_ip()).delete()
    db.session.commit()


def prune_attempts(now):
    from .models import AuthAttempt

    AuthAttempt.query.filter(AuthAttempt.created_at < now - timedelta(days=1)).delete()
    db.session.commit()
