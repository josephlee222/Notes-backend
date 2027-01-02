"""REST endpoints behind the PWA's AI settings: connected apps, access tokens, the "Allow AI apps"
switch, and the admin MCP controls."""
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from . import mcp_views
from .extensions import db
from .mcp_auth import PAT_DAYS, SCOPES, create_pat, mcp_globally_enabled, revoke_grant, set_mcp_globally_enabled
from .models import McpAudit, McpGrant, McpToken, User, utcnow
from .notes import MAX_TAG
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
        # Interactive cards: the user's switch, and whether the server and admin let this user have them.
        "views_enabled": bool(user.mcp_views_enabled),
        "views_available": mcp_views.allowed_for(user),
    })


@bp.put("/mcp/settings")
@login_required
def update_settings(user):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        user.mcp_enabled = bool(data["enabled"])
    if "views_enabled" in data:
        user.mcp_views_enabled = bool(data["views_enabled"])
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


def clean_label_limit(value):
    """None for no limit, else a list of 1 to 20 distinct label names. A list without any is refused: the app would
    see every note, when what was asked for is some of them."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise APIError("label_limit must be a list of label names, or null for no limit")
    out = []
    for v in value:
        v = v.strip()[:MAX_TAG]
        if v and v.lower() not in {o.lower() for o in out}:
            out.append(v)
    if len(out) > 20:
        raise APIError("label_limit can hold at most 20 labels")
    if not out:
        raise APIError("label_limit needs at least one label, or null for no limit")
    return out


@bp.patch("/mcp/grants/<int:grant_id>")
@login_required
def update_grant(user, grant_id):
    """Change a connection: its name, the labels it is limited to (label_limit, null for every note), or whether
    it shows interactive cards (views_enabled)."""
    g = _own_grant(user, grant_id)
    data = request.get_json(silent=True) or {}
    if "label_limit" in data:
        g.label_limit = clean_label_limit(data["label_limit"])
    if "name" in data:
        name = str(data["name"] or "").strip()[:80]
        if not name:
            raise APIError("Name can't be empty")
        g.name = name
    if "views_enabled" in data:
        g.views_enabled = bool(data["views_enabled"])
    db.session.commit()
    return jsonify(g.to_dict())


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
        raise APIError("Token name is required")
    days = data.get("days", 90)
    if days not in PAT_DAYS:
        raise APIError("days must be one of " + ", ".join(map(str, PAT_DAYS)))
    if McpGrant.query.filter_by(user_id=user.id, kind="pat", revoked_at=None).count() >= 20:
        raise APIError("You can have at most 20 access tokens; revoke one first")
    if not user.mcp_enabled:
        user.mcp_enabled = True  # creating a token is an explicit opt-in
    grant, raw = create_pat(user, name, data.get("scopes") or ["notes:read"], days,
                            clean_label_limit(data.get("label_limit")))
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
    since = now - timedelta(days=1)
    outcomes = dict(db.session.query(McpAudit.outcome, db.func.count())
                    .filter(McpAudit.created_at > since).group_by(McpAudit.outcome).all())
    by_tool = db.session.query(McpAudit.tool, db.func.count(), db.func.avg(McpAudit.duration_ms),
                               db.func.max(McpAudit.duration_ms)) \
        .filter(McpAudit.created_at > since).group_by(McpAudit.tool).all()
    errs = dict(db.session.query(McpAudit.tool, db.func.count())
                .filter(McpAudit.created_at > since, McpAudit.outcome == "error").group_by(McpAudit.tool).all())
    tools = sorted(({"tool": t, "calls": n, "errors": errs.get(t, 0),
                     "avg_ms": round(avg) if avg is not None else None, "max_ms": mx}
                    for t, n, avg, mx in by_tool), key=lambda x: (-x["errors"], -x["calls"]))
    recent = McpAudit.query.filter(McpAudit.outcome == "error").order_by(McpAudit.created_at.desc()).limit(20).all()
    return jsonify({"enabled": mcp_globally_enabled(), "env_enabled": bool(current_app.config["MCP_ENABLED"]),
                    "calls_24h": day, "calls_7d": week, "server_url": current_app.config["MCP_RESOURCE_URL"],
                    "errors_24h": outcomes.get("error", 0), "limited_24h": outcomes.get("limited", 0),
                    "denied_24h": outcomes.get("denied", 0), "tools_24h": tools,
                    "recent_errors": [dict(r.to_dict(), user_id=r.user_id, duration_ms=r.duration_ms)
                                      for r in recent],
                    "users": users, "cards": mcp_views.summary_for_admin()})


@bp.put("/admin/mcp")
@admin_required
def admin_toggle(user):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        set_mcp_globally_enabled(bool(data["enabled"]))
    if "cards_mode" in data:
        if data["cards_mode"] not in mcp_views.MODES:
            raise APIError("cards_mode must be one of: " + ", ".join(mcp_views.MODES))
        mcp_views.set_mode(data["cards_mode"])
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
