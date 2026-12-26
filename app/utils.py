from datetime import datetime, timezone
from functools import wraps

import ipaddress
import os
import shutil
import unicodedata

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
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise APIError(f"Invalid {field}")
    # Far enough from the ends of the calendar that adding or taking off a few months can't fail.
    if not 1900 <= dt.year <= 9000:
        raise APIError(f"Invalid {field}")
    return dt


def text_field(data, key, limit=None):
    """A text from a request's body, trimmed ("" when it isn't there)."""
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise APIError(f"{key} must be text")
    value = value.strip()
    if limit and len(value) > limit:
        raise APIError(f"{key.replace('_', ' ').capitalize()} can be at most {limit} characters")
    return value


NAME_MAX = 60  # a display name: it is sent along with every shared note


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


def find_user(name):
    """The account of this name, whatever its case; of two that differ only in case (possible with accented letters until
    Dec 2026) the one spelled exactly like this."""
    found = User.query.filter(db.func.lower(User.username) == name.lower()).order_by(User.id).all()
    return next((u for u in found if u.username == name), found[0] if found else None)


def validate_username(username):
    if not isinstance(username, str):
        raise APIError("Username is required")
    username = username.strip()
    # Two characters are a whole name in Chinese, Japanese or Korean (山田). In Latin letters they are more likely a slip.
    short = len(username) == 2 and all(c.isalpha() and "LATIN" not in unicodedata.name(c, "") for c in username)
    if not (3 <= len(username) <= 64 or short):
        raise APIError("Username must be 3-64 characters")
    if not all(c.isalnum() or c in "._-" for c in username):
        raise APIError("Username may only contain letters, numbers, '.', '_' and '-'")
    return username


def validate_password(password):
    """For new passwords only: shorter ones from before keep working."""
    least = current_app.config["PASSWORD_MIN_LENGTH"]
    if not isinstance(password, str) or len(password) < least:
        raise APIError(f"Password must be at least {least} characters")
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


def write_upload(stream, path):
    """Write an uploaded file: under a temporary name first, so nothing (a backup, say) ever finds half of it."""
    part = path + ".part"
    try:
        with open(part, "wb") as f:
            shutil.copyfileobj(stream, f, 1024 * 1024)
        os.replace(part, path)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise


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
    """Real visitor IP, for counting. Behind Cloudflare the TCP peer is a Cloudflare edge, so prefer CF-Connecting-IP.
    One IPv6 line has billions of addresses, so those count by their /64."""
    ip = request.remote_addr or "unknown"
    if current_app.config.get("TRUST_CF_CONNECTING_IP", True):
        ip = request.headers.get("CF-Connecting-IP", "").strip() or ip
    try:
        parsed = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return ip[:64]
    if parsed.version == 4:
        return str(parsed)
    return str(parsed.ipv4_mapped or ipaddress.ip_network((parsed, 64), strict=False))


# Rows of auth_attempts that aren't failures: an address that has signed in to an account ("known", kept much longer),
# and a turn taken by an address that hasn't while the account is being guessed at.
KNOWN, TURN = "known", "login_turn"
KNOWN_DAYS = 90


def _name(username):
    return (username or "").lower()[:64] or None


def check_rate_limit(kind, username=None):
    """Raise 429 after too many recent failures of this kind: from this address, or for this account."""
    from .models import AuthAttempt, utcnow

    cfg = current_app.config
    window = timedelta(minutes=cfg["RATE_LIMIT_WINDOW_MINUTES"])
    recent = AuthAttempt.query.filter(AuthAttempt.kind == kind, AuthAttempt.created_at > utcnow() - window)
    by_user = recent.filter(AuthAttempt.username == _name(username))
    if kind == "password":
        # The current password, asked again in Settings: whoever tries is signed in already, so it counts per account.
        if by_user.count() >= cfg["LOGIN_MAX_PER_USERNAME"]:
            raise _too_many(by_user, window)
        return
    ip = client_ip()
    here = recent.filter(AuthAttempt.ip == ip)
    if here.count() >= (cfg["LOGIN_MAX_PER_IP"] if kind == "login" else cfg["REGISTER_MAX_PER_IP"]):
        raise _too_many(here, window)
    if kind != "login" or not username:
        return
    # Failures for a username are counted per address, so guesses from elsewhere can't lock the real owner out.
    failed_here = by_user.filter(AuthAttempt.ip == ip).count()
    if failed_here >= cfg["LOGIN_MAX_PER_USERNAME"]:
        raise _too_many(here, window)
    # Many failures across all addresses are a spread-out guessing attack. An address that has signed in to the
    # account before isn't part of it. The others get one try each, and one every few seconds between them.
    if by_user.count() >= cfg["LOGIN_MAX_PER_USERNAME_ALL"] and not _known_address(username, ip):
        if failed_here:
            raise _too_many(here, window)
        _take_turn(username, ip, timedelta(seconds=cfg["LOGIN_TURN_SECONDS"]))


def _too_many(attempts, window):
    """The 429 to raise; the way is free again when the oldest of these attempts is out of the window."""
    from .models import AuthAttempt, utcnow

    oldest = attempts.order_by(AuthAttempt.created_at).first()
    left = (oldest.created_at + window - utcnow()) if oldest else window
    err = APIError("Too many attempts. Please wait a few minutes and try again.", 429)
    err.retry_after = max(1, int(left.total_seconds()))
    return err


def _known_address(username, ip):
    from .models import AuthAttempt

    return db.session.query(AuthAttempt.query.filter_by(kind=KNOWN, username=_name(username), ip=ip).exists()).scalar()


def _take_turn(username, ip, every):
    """Take the one try per `every` that unknown addresses share for this username, or raise 429. One statement checks
    and takes it, so requests at the same moment can't share a turn."""
    from .models import AuthAttempt, utcnow

    now = utcnow()
    turns = AuthAttempt.query.filter(AuthAttempt.kind == TURN, AuthAttempt.username == _name(username),
                                     AuthAttempt.created_at > now - every)
    row = {"kind": TURN, "ip": ip, "username": _name(username), "created_at": now}
    values = [db.literal(v, AuthAttempt.__table__.c[k].type) for k, v in row.items()]
    taken = db.session.execute(db.insert(AuthAttempt).from_select(
        list(row), db.select(*values).where(~turns.exists()))).rowcount
    db.session.commit()
    if not taken:
        raise _too_many(turns, every)


def record_attempt(kind, username=None):
    from .models import AuthAttempt, utcnow

    db.session.add(AuthAttempt(kind=kind, ip=client_ip(), username=_name(username), created_at=utcnow()))
    db.session.commit()


def record_sign_in(username):
    """A right password: forget this address's failures for the account, and remember the address as one of its own."""
    from .models import AuthAttempt

    ip = client_ip()
    AuthAttempt.query.filter(AuthAttempt.kind.in_(["login", KNOWN]), AuthAttempt.username == _name(username),
                             AuthAttempt.ip == ip).delete()
    record_attempt(KNOWN, username)


def clear_attempts(kind, username):
    from .models import AuthAttempt

    AuthAttempt.query.filter_by(kind=kind, username=_name(username)).delete()
    db.session.commit()


def prune_attempts(now):
    from .models import AuthAttempt

    known = AuthAttempt.kind == KNOWN
    AuthAttempt.query.filter(~known, AuthAttempt.created_at < now - timedelta(days=1)).delete()
    AuthAttempt.query.filter(known, AuthAttempt.created_at < now - timedelta(days=KNOWN_DAYS)).delete()
    db.session.commit()
