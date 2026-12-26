"""Interactive cards for AI apps (MCP Apps): who gets them, the built card bundle, and usage numbers.

Shared by the Flask API (settings, admin hub) and the MCP server (mcp_server/views.py), so it has no MCP imports.
A card shows only when every switch allows it:
  MCP_APPS_ENABLED (server env) > admin mode (off / admins / everyone) > the user's switch > the app's switch,
and the AI app says it can render cards (McpGrant.ui_capable or the request's own capabilities).
"""
import hashlib
import os
from datetime import timedelta

from flask import current_app

from .extensions import db
from .models import AppSetting, McpAudit, utcnow

MODES = ("off", "admins", "everyone")
DEFAULT_MODE = "admins"  # first rollout: admins try cards before everyone else gets them
BUNDLE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "mcp_server", "ui", "dist", "app.html")

_bundle_cache = {}


def env_enabled():
    return bool(current_app.config.get("MCP_APPS_ENABLED", True))


def mode():
    row = db.session.get(AppSetting, "mcp_views_mode")
    return row.value if row is not None and row.value in MODES else DEFAULT_MODE


def set_mode(value):
    if value not in MODES:
        raise ValueError(value)
    row = db.session.get(AppSetting, "mcp_views_mode")
    if row is None:
        row = AppSetting(key="mcp_views_mode")
        db.session.add(row)
    row.value = value
    db.session.commit()


def allowed_for(user):
    """Server and admin switches: may this user see cards at all (before their own switch)?"""
    if not env_enabled() or bundle() is None:
        return False
    m = mode()
    return m == "everyone" or (m == "admins" and bool(user.is_admin))


def enabled_for(user, grant):
    """Every switch, without the client check."""
    return allowed_for(user) and bool(user.mcp_views_enabled) and bool(grant.views_enabled)


def bundle(path=None):
    """The built card app as {"html", "hash", "size"}, or None when it hasn't been built (cards then stay off).
    Re-read only when the file changes. (Tests set MCP_UI_BUNDLE to a file of their own.)"""
    path = path or current_app.config.get("MCP_UI_BUNDLE") or BUNDLE_PATH
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    hit = _bundle_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    with open(path, encoding="utf-8") as f:
        html = f.read()
    info = {"html": html, "hash": hashlib.sha256(html.encode()).hexdigest()[:12], "size": len(html.encode())}
    _bundle_cache[path] = (key, info)
    return info


def image_origin():
    """Where note images are served from; the only origin a card may load anything from."""
    cfg = current_app.config
    origin = cfg.get("MCP_UI_IMAGE_ORIGIN") or cfg.get("PUBLIC_URL") or cfg["OAUTH_ISSUER"]
    return origin.rstrip("/")


def stats(days=7):
    """Cards shown, card actions and card errors over the last few days."""
    since = utcnow() - timedelta(days=days)
    q = McpAudit.query.filter(McpAudit.created_at > since)
    shown = q.filter(McpAudit.view.isnot(None), ~McpAudit.tool.like("ui\\_%", escape="\\")).count()
    actions = q.filter(McpAudit.tool.like("ui\\_%", escape="\\"))
    return {"days": days, "shown": shown, "actions": actions.filter(McpAudit.outcome == "ok").count(),
            "errors": actions.filter(McpAudit.outcome.in_(("error", "denied", "limited"))).count()}


def summary_for_admin():
    b = bundle()
    return {"env_enabled": env_enabled(), "mode": mode(), "modes": list(MODES), "built": b is not None,
            "bundle_hash": b["hash"] if b else None, "bundle_bytes": b["size"] if b else None, **{"stats": stats()}}
