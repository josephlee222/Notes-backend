import time
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import create_access_token, get_jwt

from . import appearance, locked, modules
from .accounts import delete_account
from .extensions import db
from .models import User, check_missing_user
from .modules.custom import asked
from .push import drop_subscriptions
from .utils import (NAME_MAX, APIError, check_rate_limit, clear_attempts, default_quota, find_user,
                    login_required, record_attempt, record_sign_in, text_field, validate_password, validate_username)

bp = Blueprint("auth", __name__, url_prefix="/api/auth")

RENEW_AFTER = timedelta(days=7)


def new_token(user):
    return create_access_token(identity=str(user.id), additional_claims={"tv": user.token_version or 0})


def _renewed_token():
    """A new token in place of this request's when that is a week old, so that only a device nobody uses for
    JWT_EXPIRES_DAYS is signed out. It keeps the version it was made with (tv): after "Sign out other devices" or a new
    password, a renewed token is as useless as the one it came from, also when both happen at the same moment."""
    old = get_jwt()
    after = min(RENEW_AFTER, current_app.config["JWT_ACCESS_TOKEN_EXPIRES"] / 2)
    if time.time() - old["iat"] < after.total_seconds():
        return None
    return create_access_token(identity=old["sub"], additional_claims={"tv": old.get("tv", 0)})


def _token_response(user, status=200):
    token = new_token(user)
    return jsonify({"token": token, "user": _me(user)}), status


@bp.post("/register")
def register():
    if not current_app.config["ALLOW_REGISTRATION"]:
        raise APIError("Registration is disabled", 403)
    check_rate_limit("register")
    data = request.get_json(silent=True) or {}
    username = validate_username(data.get("username"))
    password = validate_password(data.get("password"))
    if find_user(username):
        raise APIError("Username already taken", 409)
    user = User(username=username, display_name=text_field(data, "display_name", NAME_MAX) or None,
                storage_quota=default_quota())
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    record_attempt("register", username)  # counts sign-ups per IP
    record_sign_in(username)
    return _token_response(user, 201)


@bp.post("/login")
def login():
    data = request.get_json(silent=True) or {}
    username = text_field(data, "username")
    password = data.get("password")
    if not isinstance(password, str):
        password = ""
    check_rate_limit("login", username)
    user = find_user(username)
    # A name nobody has takes as long to refuse as a wrong password, so the time doesn't tell which names exist.
    if not (user.check_password(password) if user else check_missing_user(password)):
        record_attempt("login", username)
        raise APIError("Invalid username or password", 401)
    if not user.is_active:
        raise APIError("Account disabled", 403)
    record_sign_in(username)
    return _token_response(user)


def _check_current_password(user, password, message):
    """The password asked again before something that can't be undone, with a limit on wrong tries."""
    check_rate_limit("password", user.username)
    if not user.check_password(str(password or "")):
        record_attempt("password", user.username)
        raise APIError(message, 403)
    clear_attempts("password", user.username)


def _me(user):
    d = user.to_dict()
    d["lock"], d["old_locks"] = locked.lock_of(user), locked.old_locks_of(user)
    d["modules"] = modules.as_list(user)
    d["appearance"] = appearance.of(user)
    return {**d, **asked.in_me(user)}


@bp.get("/me")
@login_required
def me(user):
    out = _me(user)
    token = _renewed_token()
    return jsonify({**out, "token": token} if token else out)


@bp.put("/me")
@login_required
def update_me(user):
    data = request.get_json(silent=True) or {}
    password_changed = False
    if data.get("new_password"):  # before anything changes: a wrong try is saved at once
        _check_current_password(user, data.get("current_password"), "Current password is incorrect")
    if "display_name" in data:
        user.display_name = text_field(data, "display_name", NAME_MAX) or None
    if data.get("new_password"):
        user.set_password(validate_password(data["new_password"]))
        # Sign out every other device; this device gets a fresh token in the response.
        user.token_version = (user.token_version or 0) + 1
        _drop_other_subscriptions(user, data)
        password_changed = True
    if "lock" in data:
        locked.set_lock(user, data)
    db.session.commit()
    out = _me(user)
    if password_changed:
        out["token"] = new_token(user)
    return jsonify(out)


def _drop_other_subscriptions(user, data):
    """The other devices are signed out, so they get no more reminders. push_endpoint: this device's own subscription
    (null: it has none). An earlier version of the web app doesn't name one: then all of them stay."""
    if "push_endpoint" in data:
        drop_subscriptions(user.id, keep=data["push_endpoint"])


@bp.post("/logout-all")
@login_required
def logout_all(user):
    """Sign out every device, including this one... unless keep_current is true (default)."""
    data = request.get_json(silent=True) or {}
    keep = data.get("keep_current", True)
    user.token_version = (user.token_version or 0) + 1
    if keep:
        _drop_other_subscriptions(user, data)
    else:
        drop_subscriptions(user.id)
    db.session.commit()
    if keep:
        return jsonify({"ok": True, "token": new_token(user)})
    return jsonify({"ok": True})


@bp.delete("/me")
@login_required
def delete_me(user):
    data = request.get_json(silent=True) or {}
    _check_current_password(user, data.get("password"), "Password is incorrect")
    if user.is_admin and User.query.filter(
        User.is_admin.is_(True), User.is_active.is_(True), User.id != user.id
    ).count() == 0:
        raise APIError("Can't delete the last active admin", 400)
    delete_account(user)
    return jsonify({"ok": True})
