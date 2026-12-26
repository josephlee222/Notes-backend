"""Grants and tokens for AI apps (MCP): OAuth access/refresh tokens and personal access tokens.

Tokens are random strings stored only as SHA-256 hashes. Each belongs to a McpGrant, which ties it to
one user, a set of scopes and the user's token_version at issue time, so changing the password or
signing out everywhere disconnects AI apps too.
"""
import hashlib
import secrets
from datetime import timedelta

from flask import current_app

from .extensions import db
from .models import McpGrant, McpToken, User, utcnow

SCOPES = {
    "notes:read": "Read your notes",
    "notes:write": "Create and edit notes",
    "notes:trash": "Move notes to the trash",
    "notes:share": "Share notes with people",
}
OFFLINE = "offline_access"
DEFAULT_SCOPES = ["notes:read", "notes:write"]
ACCESS_PREFIX, REFRESH_PREFIX, PAT_PREFIX = "nta_", "ntr_", "ntp_"
PAT_DAYS = (30, 90, 365)
UNUSED_CLIENT_DAYS = 7


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def clean_scopes(raw, allow_offline=True):
    """Normalise a space-separated string or list into known scopes; notes:read is always included."""
    items = raw.split() if isinstance(raw, str) else list(raw or [])
    known = [s for s in SCOPES if s in items]
    if "notes:read" not in known:
        known.insert(0, "notes:read")
    if allow_offline and OFFLINE in items:
        known.append(OFFLINE)
    return known


def mcp_globally_enabled():
    """The server-wide AI switch: the MCP_ENABLED env, then the admin's policy for the AI apps module."""
    if not current_app.config.get("MCP_ENABLED", True):
        return False
    from .modules import policies
    return policies()["ai"] != "off"


def set_mcp_globally_enabled(enabled):
    """Admin › AI apps' server switch, kept as the AI apps module's policy: off, or back to the policy before."""
    from .modules import MODULES, policies, set_policy
    if not enabled:
        set_policy("ai", "off")
    elif policies()["ai"] == "off":
        set_policy("ai", MODULES["ai"].default_policy)


def _new_token(prefix, grant, kind, expires_at):
    raw = prefix + secrets.token_urlsafe(30)
    db.session.add(McpToken(token_hash=hash_token(raw), grant_id=grant.id, kind=kind, prefix=raw[:12],
                            expires_at=expires_at, created_at=utcnow()))
    return raw


def issue_oauth_tokens(grant):
    """New access token (+ refresh token when offline_access was granted). Caller commits."""
    cfg = current_app.config
    now = utcnow()
    access = _new_token(ACCESS_PREFIX, grant, "access", now + timedelta(seconds=cfg["MCP_ACCESS_TOKEN_SECONDS"]))
    out = {"access_token": access, "token_type": "Bearer", "expires_in": cfg["MCP_ACCESS_TOKEN_SECONDS"],
           "scope": " ".join(grant.scope_list)}
    if OFFLINE in grant.scope_list:
        out["refresh_token"] = _new_token(REFRESH_PREFIX, grant, "refresh",
                                          now + timedelta(days=cfg["MCP_REFRESH_TOKEN_DAYS"]))
    return out


def create_pat(user, name, scopes, days, label_limit=None):
    if days not in PAT_DAYS:
        raise ValueError("expiry")
    now = utcnow()
    grant = McpGrant(user_id=user.id, kind="pat", name=name, scopes=" ".join(clean_scopes(scopes, False)),
                     token_version=user.token_version or 0, created_at=now, expires_at=now + timedelta(days=days))
    grant.label_limit = label_limit
    db.session.add(grant)
    db.session.flush()
    raw = PAT_PREFIX + secrets.token_urlsafe(30)
    db.session.add(McpToken(token_hash=hash_token(raw), grant_id=grant.id, kind="pat", prefix=raw[:12],
                            expires_at=grant.expires_at, created_at=now))
    db.session.commit()
    return grant, raw


def revoke_grant(grant, now=None):
    now = now or utcnow()
    grant.revoked_at = grant.revoked_at or now
    McpToken.query.filter_by(grant_id=grant.id).delete()


def grant_problem(grant, user, now=None):
    """Why a grant can't be used right now, or None."""
    now = now or utcnow()
    if grant is None or grant.revoked_at is not None:
        return "This connection was disconnected"
    if user is None or not user.is_active:
        return "Account disabled"
    if (user.token_version or 0) != grant.token_version:
        return "Your password changed or you signed out everywhere; reconnect this app"
    if grant.expires_at is not None and grant.expires_at < now:
        return "This access token has expired"
    idle = timedelta(days=current_app.config["MCP_IDLE_REVOKE_DAYS"])
    if now - (grant.last_used_at or grant.created_at) > idle:
        return "This connection was unused for too long; reconnect this app"
    return None


def verify_access_token(raw):
    """Return (grant, user) for a valid MCP access token or personal access token, else (None, None)."""
    if not raw or not raw.startswith((ACCESS_PREFIX, PAT_PREFIX)):
        return None, None
    tok = db.session.get(McpToken, hash_token(raw))
    now = utcnow()
    if tok is None or tok.kind not in ("access", "pat"):
        return None, None
    if tok.expires_at is not None and tok.expires_at < now:
        return None, None
    grant = tok.grant
    user = db.session.get(User, grant.user_id) if grant else None
    if grant_problem(grant, user, now):
        return None, None
    return grant, user


def touch_grant(grant, ip, commit=True):
    """Update the grant's "last used" (at most once a minute). With commit=False the caller commits."""
    now = utcnow()
    if grant.last_used_at is None or now - grant.last_used_at > timedelta(minutes=1) or grant.last_ip != ip:
        grant.last_used_at = now
        grant.last_ip = (ip or "")[:64] or None
        if commit:
            db.session.commit()


def prune(now=None):
    """Drop expired tokens and codes, unused apps, revoke idle grants, trim the audit log. Run by the main worker."""
    from .models import McpAudit, OAuthClient, OAuthCode
    now = now or utcnow()
    McpToken.query.filter(McpToken.expires_at.isnot(None), McpToken.expires_at < now).delete()
    McpToken.query.filter(McpToken.replaced_at.isnot(None),
                          McpToken.replaced_at < now - timedelta(days=1)).delete()
    OAuthCode.query.filter(OAuthCode.expires_at < now - timedelta(hours=1)).delete()
    days = current_app.config["MCP_AUDIT_RETENTION_DAYS"]
    McpAudit.query.filter(McpAudit.created_at < now - timedelta(days=days)).delete()
    idle = now - timedelta(days=current_app.config["MCP_IDLE_REVOKE_DAYS"])
    for g in McpGrant.query.filter(McpGrant.revoked_at.is_(None)).all():
        if (g.last_used_at or g.created_at) < idle or (g.expires_at is not None and g.expires_at < now):
            revoke_grant(g, now)
    # Anyone can register an app, so ones nobody connected within a week go. One that ever had a connection stays: it
    # may come back with the same id.
    OAuthClient.query.filter(
        OAuthClient.created_at < now - timedelta(days=UNUSED_CLIENT_DAYS),
        ~db.exists().where(McpGrant.client_id == OAuthClient.client_id),
    ).delete(synchronize_session=False)
    db.session.commit()
