from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import create_access_token

from . import modules
from .extensions import db
from .models import User, check_missing_user
from .push import drop_subscriptions
from .utils import (KNOWN, NAME_MAX, APIError, check_rate_limit, clear_attempts, default_quota, delete_user_files,
                    login_required, record_attempt, record_sign_in, text_field, validate_password, validate_username)

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


def new_token(user):
    return create_access_token(identity=str(user.id), additional_claims={"tv": user.token_version or 0})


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
    if User.query.filter(db.func.lower(User.username) == username.lower()).first():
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
    user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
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
    import json
    d = user.to_dict()
    try:
        d["lock"] = json.loads(user.lock_json) if user.lock_json else None
    except ValueError:
        d["lock"] = None
    d["modules"] = modules.as_list(user)
    return d


@bp.get("/me")
@login_required
def me(user):
    return jsonify(_me(user))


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
        drop_subscriptions(user.id, keep=data.get("push_endpoint"))
        password_changed = True
    if "lock" in data:
        import json
        lock = data.get("lock")
        if lock is None:
            user.lock_json = None
        else:
            raw = json.dumps(lock)
            if len(raw) > 4096:
                raise APIError("lock is too large")
            user.lock_json = raw
    db.session.commit()
    out = _me(user)
    if password_changed:
        out["token"] = new_token(user)
    return jsonify(out)


@bp.post("/logout-all")
@login_required
def logout_all(user):
    """Sign out every device, including this one... unless keep_current is true (default)."""
    data = request.get_json(silent=True) or {}
    keep = data.get("keep_current", True)
    user.token_version = (user.token_version or 0) + 1
    # push_endpoint: this device's own push subscription, so it keeps getting reminders.
    drop_subscriptions(user.id, keep=data.get("push_endpoint") if keep else None)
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
        raise APIError("Cannot delete the last active admin", 400)
    delete_user_files(user)
    clear_attempts(KNOWN, user.username)
    db.session.delete(user)
    db.session.commit()
    return jsonify({"ok": True})
