"""REST endpoints behind the PWA's AI settings: connected apps, access tokens, the "Allow AI apps"
switch, and the admin MCP controls."""
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from .extensions import db
from .mcp_auth import PAT_DAYS, SCOPES, create_pat, mcp_globally_enabled, revoke_grant, set_mcp_globally_enabled
from .models import McpAudit, McpGrant, McpToken, User, utcnow
from .utils import APIError, admin_required, login_required

bp = Blueprint("mcp_api", __name__, url_prefix="/api")


def _active_grants(user, kind):
    return McpGrant.query.filter_by(user_id=user.id, kind=kind, revoked_at=None) \
        .order_by(McpGrant.created_at.desc()).all()


def _own_grant(user, grant_id):
    g = db.session.get(McpGrant, grant_id)
    if g is None or g.user_id != user.id or g.revoked_at is not None:
        raise APIError("Not found", 404)
    return g


@bp.get("/mcp/settings")
@login_required
def settings(user):
    return jsonify({
        "enabled": bool(user.mcp_enabled),
        "globally_enabled": mcp_globally_enabled(),
        "server_url": current_app.config["MCP_RESOURCE_URL"],
        "scopes": [{"scope": k, "label": v} for k, v in SCOPES.items()],
        "token_days": list(PAT_DAYS),
    })


@bp.put("/mcp/settings")
@login_required
def update_settings(user):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        user.mcp_enabled = bool(data["enabled"])
        db.session.commit()
    return settings.__wrapped__(user)


@bp.get("/mcp/apps")
@login_required
def list_apps(user):
    return jsonify({"apps": [g.to_dict() for g in _active_grants(user, "oauth")]})


@bp.get("/mcp/grants/<int:grant_id>/activity")
@login_required
def activity(user, grant_id):
    g = _own_grant(user, grant_id)
    rows = McpAudit.query.filter_by(grant_id=g.id).order_by(McpAudit.created_at.desc()).limit(50).all()
    return jsonify({"grant": g.to_dict(), "activity": [r.to_dict() for r in rows]})


@bp.delete("/mcp/grants/<int:grant_id>")
@login_required
def disconnect(user, grant_id):
    g = _own_grant(user, grant_id)
    revoke_grant(g)
    db.session.commit()
    return jsonify({"ok": True})


@bp.get("/mcp/tokens")
@login_required
def list_tokens(user):
    out = []
    for g in _active_grants(user, "pat"):
        tok = McpToken.query.filter_by(grant_id=g.id, kind="pat").first()
        out.append(g.to_dict(prefix=tok.prefix if tok else None))
    return jsonify({"tokens": out})


@bp.post("/mcp/tokens")
@login_required
def new_token(user):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise APIError("Give the token a name")
    days = data.get("days", 90)
    if days not in PAT_DAYS:
        raise APIError("days must be one of " + ", ".join(map(str, PAT_DAYS)))
    if McpGrant.query.filter_by(user_id=user.id, kind="pat", revoked_at=None).count() >= 20:
        raise APIError("You can have at most 20 access tokens; revoke one first")
    if not user.mcp_enabled:
        user.mcp_enabled = True  # creating a token is an explicit opt-in
    grant, raw = create_pat(user, name, data.get("scopes") or ["notes:read"], days)
    return jsonify({"token": raw, **grant.to_dict(prefix=raw[:12])}), 201


# ---- admin -------------------------------------------------------------------

@bp.get("/admin/mcp")
@admin_required
def admin_overview(user):
    now = utcnow()
    day = McpAudit.query.filter(McpAudit.created_at > now - timedelta(days=1)).count()
    week = McpAudit.query.filter(McpAudit.created_at > now - timedelta(days=7)).count()
    rows = db.session.query(McpGrant.user_id, db.func.count()).filter(McpGrant.revoked_at.is_(None)) \
        .group_by(McpGrant.user_id).all()
    calls = dict(db.session.query(McpAudit.user_id, db.func.count())
                 .filter(McpAudit.created_at > now - timedelta(days=7)).group_by(McpAudit.user_id).all())
    users = []
    for uid, n in rows:
        u = db.session.get(User, uid)
        if u:
            users.append({"user_id": u.id, "username": u.username, "display_name": u.display_name,
                          "connections": n, "calls_7d": calls.get(uid, 0), "enabled": bool(u.mcp_enabled)})
    users.sort(key=lambda x: -x["calls_7d"])
    return jsonify({"enabled": mcp_globally_enabled(), "env_enabled": bool(current_app.config["MCP_ENABLED"]),
                    "calls_24h": day, "calls_7d": week, "server_url": current_app.config["MCP_RESOURCE_URL"],
                    "users": users})


@bp.put("/admin/mcp")
@admin_required
def admin_toggle(user):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        set_mcp_globally_enabled(bool(data["enabled"]))
    return admin_overview.__wrapped__(user)


@bp.delete("/admin/users/<int:user_id>/mcp")
@admin_required
def admin_disconnect_user(user, user_id):
    target = db.session.get(User, user_id)
    if target is None:
        raise APIError("User not found", 404)
    now = utcnow()
    n = 0
    for g in McpGrant.query.filter_by(user_id=target.id, revoked_at=None).all():
        revoke_grant(g, now)
        n += 1
    if request.args.get("disable", "").lower() in ("1", "true"):
        target.mcp_enabled = False
    db.session.commit()
    return jsonify({"disconnected": n})
