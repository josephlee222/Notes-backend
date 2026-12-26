"""OAuth 2.1 authorization server for AI apps that connect to the MCP server.

Endpoints (issuer = OAUTH_ISSUER, normally https://notes-api.cat2.link):
- GET  /.well-known/oauth-authorization-server   RFC 8414 metadata
- GET  /oauth/authorize                           checks the request, then sends the browser to the PWA consent page
- GET  /api/oauth/request                         (signed-in user) what the consent page should show
- POST /api/oauth/consent                         (signed-in user) approve (permissions, labels) or deny; returns the
                                                  redirect URL
- POST /oauth/token                               authorization_code (PKCE S256) and refresh_token (rotating)
- POST /oauth/register                            Dynamic Client Registration (public clients only)
- POST /oauth/revoke                              RFC 7009

Clients identify themselves either with a Client ID Metadata Document (client_id is an https URL) or
through Dynamic Client Registration.
"""
import base64
import hashlib
import html
import json
import re
import secrets
import time
import unicodedata
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from flask import Blueprint, current_app, jsonify, redirect, request
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import safe_http
from .extensions import db
from .http_body import whole_text
from .mcp_api import clean_label_limit
from .mcp_auth import (DEFAULT_SCOPES, OFFLINE, SCOPES, clean_scopes, grant_problem, hash_token, issue_oauth_tokens,
                       mcp_globally_enabled, revoke_grant)
from .models import AuthAttempt, McpGrant, McpToken, OAuthClient, OAuthCode, User, utcnow
from .utils import APIError, client_ip, login_required

bp = Blueprint("oauth", __name__)

CODE_SECONDS = 60
REQUEST_MAX_AGE = 900
CIMD_TTL = timedelta(hours=24)
CIMD_RETRY_SECONDS = 60  # an address that just failed isn't asked again for this long
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
NAME_MAX = 120
TURNS_TEXT = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")  # marks that set the writing direction
BLANK_LETTERS = "\u115f\u1160\u2800\u3164\uffa0"  # letters and signs to Unicode, but there is nothing to see


def _issuer():
    return current_app.config["OAUTH_ISSUER"]


def _resource():
    return current_app.config["MCP_RESOURCE_URL"]


def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="oauth-authorize")


class OAuthError(Exception):
    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error, self.description, self.status = error, description, status


@bp.errorhandler(OAuthError)
def _oauth_error(e):
    resp = jsonify({"error": e.error, "error_description": e.description})
    resp.status_code = e.status
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _throttle(bucket, per_day=None):
    """At most OAUTH_MAX_PER_MINUTE calls per IP per minute (and per_day a day) to endpoints anyone can call."""
    ip = client_ip()
    calls = AuthAttempt.query.filter(AuthAttempt.kind == bucket, AuthAttempt.ip == ip)
    if calls.filter(AuthAttempt.created_at > utcnow() - timedelta(minutes=1)).count() \
            >= current_app.config["OAUTH_MAX_PER_MINUTE"]:
        raise OAuthError("slow_down", "Too many requests, try again in a minute", 429)
    if per_day and calls.filter(AuthAttempt.created_at > utcnow() - timedelta(days=1)).count() >= per_day:
        raise OAuthError("slow_down", "Too many requests, try again tomorrow", 429)
    db.session.add(AuthAttempt(kind=bucket, ip=ip, created_at=utcnow()))
    db.session.commit()


# ---- metadata ----------------------------------------------------------------

@bp.get("/.well-known/oauth-authorization-server")
@bp.get("/.well-known/openid-configuration")
def metadata():
    iss = _issuer()
    return jsonify({
        "issuer": iss,
        "authorization_endpoint": f"{iss}/oauth/authorize",
        "token_endpoint": f"{iss}/oauth/token",
        "registration_endpoint": f"{iss}/oauth/register",
        "revocation_endpoint": f"{iss}/oauth/revoke",
        "scopes_supported": list(SCOPES) + [OFFLINE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": f"{current_app.config['FRONTEND_URL']}/settings?page=ai",
    })


# ---- clients -----------------------------------------------------------------

def _is_loopback(parsed):
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in LOOPBACK_HOSTS


def _valid_redirect(uri):
    if not isinstance(uri, str) or len(uri) > 1024 or "#" in uri:
        return False
    p = urlparse(uri)
    if p.scheme == "https":
        return bool(p.hostname)
    if _is_loopback(p):
        return True
    # Private-use URI schemes of native apps (e.g. "cursor://..."), never web-dangerous ones.
    return bool(SCHEME_RE.match(p.scheme or "")) and p.scheme not in ("http", "javascript", "data", "file", "vbscript")


def _app_name(value, fallback):
    """What an app calls itself, as one line of text that can't turn around or hide the words next to it. The fallback
    when there is nothing to see in it: invisible characters stay only beside others (they join emoji and letters)."""
    name = " ".join(TURNS_TEXT.sub("", whole_text(str(value or ""))).split())[:NAME_MAX]
    seen = any(unicodedata.category(c)[0] not in "CMZ" and c not in BLANK_LETTERS for c in name)
    return name if seen else fallback


def redirect_allowed(client, uri):
    """Exact match, except loopback redirects, which match with the port ignored (RFC 8252 7.3)."""
    if not isinstance(uri, str):
        return False
    if uri in client.redirect_uris:
        return True
    p = urlparse(uri)
    if not _is_loopback(p):
        return False
    for reg in client.redirect_uris:
        r = urlparse(reg)
        if _is_loopback(r) and (r.hostname or "").lower() == (p.hostname or "").lower() and r.path == p.path \
                and r.query == p.query:
            return True
    return False


def fetch_cimd(url):
    """Fetch and validate a Client ID Metadata Document. Raises OAuthError."""
    allow_private = bool(current_app.config.get("OAUTH_CIMD_ALLOW_PRIVATE"))
    if not url.startswith("https://") and not allow_private:
        raise OAuthError("invalid_client", "client_id URL must use https")
    try:
        # Anyone can have this server fetch an address, so the request is small, short and never one of many.
        answer = safe_http.get(url, {"Accept": "application/json", "User-Agent": "notes-oauth/1"},
                               allow_private=allow_private)
    except safe_http.Busy:
        raise OAuthError("temporarily_unavailable", "Too many apps are connecting right now. Try again in a few "
                                                    "seconds", 503)
    except safe_http.Refused:  # no details: they would tell strangers what this server can reach
        raise OAuthError("invalid_client", "Could not fetch the client metadata document")
    if answer.status != 200:
        raise OAuthError("invalid_client", "Could not fetch the client metadata document")
    body = answer.body
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        raise OAuthError("invalid_client", "Client metadata document is not JSON")
    if not isinstance(doc, dict) or doc.get("client_id") != url:
        raise OAuthError("invalid_client", "Client metadata document's client_id does not match its URL")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(_valid_redirect(u) for u in uris):
        raise OAuthError("invalid_client", "Client metadata document has invalid redirect_uris")
    if doc.get("token_endpoint_auth_method", "none") != "none":
        raise OAuthError("invalid_client", "Only public clients (token_endpoint_auth_method none) are supported")
    return doc


_cimd_failed = {}  # url -> (time.monotonic() until which it isn't tried again, OAuthError arguments)


def _fetch_client(url):
    """fetch_cimd for a request anyone can send: limited per address, and a failure is remembered for a while."""
    until, failure = _cimd_failed.get(url, (0, None))
    if until > time.monotonic():
        raise OAuthError(*failure)
    _throttle("oauth_cimd")
    try:
        return fetch_cimd(url)
    except OAuthError as e:
        if e.status != 503:  # busy says nothing about this address
            if len(_cimd_failed) >= 200:
                _cimd_failed.clear()
            _cimd_failed[url] = (time.monotonic() + CIMD_RETRY_SECONDS, (e.error, e.description, e.status))
        raise


def get_client(client_id):
    if not client_id or not isinstance(client_id, str) or len(client_id) > 512:
        return None
    client = db.session.get(OAuthClient, client_id)
    if client_id.startswith(("https://", "http://")):
        now = utcnow()
        if client is None or client.fetched_at is None or now - client.fetched_at > CIMD_TTL:
            try:
                doc = _fetch_client(client_id)
            except OAuthError as e:
                if client is None or e.status == 400:
                    raise
                return client  # too busy to look again now: what it said last time still holds
            if client is None:
                client = OAuthClient(client_id=client_id, kind="cimd", created_at=now)
                db.session.add(client)
            client.name = _app_name(doc.get("client_name"), urlparse(client_id).hostname)[:255]
            client.redirect_uris = doc["redirect_uris"][:20]
            client.client_uri = str(doc.get("client_uri") or "")[:512] or None
            client.fetched_at = now
            db.session.commit()
    return client


@bp.post("/oauth/register")
def register():
    _throttle("oauth_reg", current_app.config["OAUTH_REGISTER_MAX_PER_DAY"])
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise OAuthError("invalid_client_metadata", "Send client metadata as JSON")
    uris = data.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or not all(_valid_redirect(u) for u in uris):
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be 1-10 https, loopback or app URIs")
    method = data.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise OAuthError("invalid_client_metadata", "Only public clients (token_endpoint_auth_method none) "
                                                    "are supported")
    client = OAuthClient(client_id="dcr_" + secrets.token_urlsafe(24), kind="dcr",
                         name=_app_name(data.get("client_name"), "Unnamed app"),
                         client_uri=str(data.get("client_uri") or "")[:512] or None, created_at=utcnow())
    client.redirect_uris = uris
    db.session.add(client)
    db.session.commit()
    return jsonify({
        "client_id": client.client_id, "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": client.name, "redirect_uris": uris, "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "scope": " ".join(list(SCOPES) + [OFFLINE]),
    }), 201


# ---- authorize ---------------------------------------------------------------

def _redirect_with(uri, **params):
    params = {k: v for k, v in params.items() if v is not None}
    params["iss"] = _issuer()
    return uri + ("&" if "?" in uri else "?") + urlencode(params)


def _error_page(message, status=400):
    body = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Can't connect</title><body style='font-family:system-ui;max-width:32rem;margin:3rem auto;"
            f"padding:0 1rem;color:#222'><h1 style='font-size:1.3rem'>This app can't connect to Notes</h1>"
            f"<p>{html.escape(message)}</p></body>")
    return body, status, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}


@bp.get("/oauth/authorize")
def authorize():
    a = request.args
    try:
        client = get_client(a.get("client_id"))
    except OAuthError as e:
        return _error_page(e.description, e.status)
    if client is None:
        return _error_page("Unknown app (client_id). Remove the connector and add it again.")
    redirect_uri = a.get("redirect_uri")
    if not redirect_uri and len(client.redirect_uris) == 1:
        redirect_uri = client.redirect_uris[0]
    if not redirect_allowed(client, redirect_uri):
        return _error_page("The app's redirect address is not registered for it.")
    state = a.get("state")

    def fail(error, description):
        return redirect(_redirect_with(redirect_uri, error=error, error_description=description, state=state))

    if a.get("response_type") != "code":
        return fail("unsupported_response_type", "Only response_type=code is supported")
    challenge = a.get("code_challenge") or ""
    if a.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
    resource = (a.get("resource") or _resource()).rstrip("/")
    if resource != _resource():
        return fail("invalid_target", f"Unknown resource; use {_resource()}")
    if not mcp_globally_enabled():
        return fail("access_denied", "AI app access is turned off on this server")
    requested = a.get("scope")
    scopes = clean_scopes(requested) if requested else DEFAULT_SCOPES + [OFFLINE]
    token = _serializer().dumps({"c": client.client_id, "r": redirect_uri, "s": scopes, "st": state,
                                 "ch": challenge, "res": resource})
    return redirect(f"{current_app.config['FRONTEND_URL']}/oauth/authorize?" + urlencode({"request": token}))


def _load_request(token):
    try:
        data = _serializer().loads(token or "", max_age=REQUEST_MAX_AGE)
    except BadSignature:
        raise APIError("This sign-in link has expired. Go back to the app and try connecting again.", 400)
    client = db.session.get(OAuthClient, data["c"])
    if client is None or not redirect_allowed(client, data["r"]):
        raise APIError("Unknown app", 400)
    return data, client


def _redirect_info(uri):
    p = urlparse(uri)
    if _is_loopback(p):
        return {"redirect_host": p.hostname, "redirect_kind": "loopback"}
    if p.scheme != "https":
        return {"redirect_host": p.scheme + "://", "redirect_kind": "app"}
    return {"redirect_host": p.hostname, "redirect_kind": "web"}


def _grant_before(user, client, redirect_uri):
    """This app's last connection (also if it was disconnected since), or None: the page is filled in with what it was
    allowed. An app that registers anew each time it connects, as many do, is the one that had this name and address
    before."""
    before = db.session.query(McpGrant, OAuthClient) \
        .join(OAuthClient, OAuthClient.client_id == McpGrant.client_id) \
        .filter(McpGrant.user_id == user.id, McpGrant.kind == "oauth").order_by(McpGrant.id.desc()).all()
    same = [g for g, c in before if c is client] \
        or [g for g, c in before if c.name == client.name and redirect_allowed(c, redirect_uri)]
    return same[0] if same else None


@bp.get("/api/oauth/request")
@login_required
def consent_info(user):
    data, client = _load_request(request.args.get("request"))
    requested = data["s"]
    before = _grant_before(user, client, data["r"])
    defaults = before.scope_list if before else DEFAULT_SCOPES
    return jsonify({
        "client_name": client.name,
        "client_id": client.client_id,
        "client_host": urlparse(client.client_id).hostname if client.kind == "cimd" else None,
        "verified_identity": client.kind == "cimd",
        **_redirect_info(data["r"]),
        "scopes": [{"scope": s, "label": label, "requested": s in requested, "required": s == "notes:read",
                    "default": s in defaults and s in requested} for s, label in SCOPES.items()],
        "offline": OFFLINE in requested,
        "label_limit": before.label_limit if before else None,
        "ai_enabled": bool(user.mcp_enabled),
        "ai_globally_enabled": mcp_globally_enabled(),
        "username": user.username,
    })


@bp.post("/api/oauth/consent")
@login_required
def consent(user):
    body = request.get_json(silent=True) or {}
    data, client = _load_request(body.get("request"))
    if not body.get("approve"):
        return jsonify({"redirect_url": _redirect_with(data["r"], error="access_denied",
                                                       error_description="The user denied access",
                                                       state=data.get("st"))})
    if not mcp_globally_enabled():
        raise APIError("AI app access is turned off on this server", 403)
    # Left out by web apps from before Dec 2026, which don't ask: the connection keeps what it has.
    limited = "label_limit" in body
    labels = clean_label_limit(body.get("label_limit"))
    if not user.mcp_enabled:
        if not body.get("enable_ai"):
            raise APIError("Turn on \"Allow AI apps\" to connect this app", 400)
        user.mcp_enabled = True
    chosen = body.get("scopes")
    chosen = set(chosen) if isinstance(chosen, list) else set(DEFAULT_SCOPES)
    scopes = [s for s in data["s"] if s in SCOPES and (s == "notes:read" or s in chosen)]
    if "notes:read" not in scopes:
        scopes.insert(0, "notes:read")
    if OFFLINE in data["s"]:
        scopes.append(OFFLINE)
    now = utcnow()
    grant = McpGrant.query.filter_by(user_id=user.id, kind="oauth", client_id=client.client_id,
                                     revoked_at=None).first()
    if grant is None:
        grant = McpGrant(user_id=user.id, kind="oauth", client_id=client.client_id, created_at=now)
        db.session.add(grant)
    grant.name = client.name
    grant.scopes = " ".join(scopes)
    if limited:
        grant.label_limit = labels
    grant.token_version = user.token_version or 0
    grant.last_used_at = now
    db.session.flush()
    code = secrets.token_urlsafe(32)
    db.session.add(OAuthCode(code_hash=hash_token(code), client_id=client.client_id, user_id=user.id,
                             grant_id=grant.id, scopes=grant.scopes, code_challenge=data["ch"],
                             redirect_uri=data["r"], resource=data["res"],
                             expires_at=now + timedelta(seconds=CODE_SECONDS)))
    db.session.commit()
    return jsonify({"redirect_url": _redirect_with(data["r"], code=code, state=data.get("st"))})


# ---- token -------------------------------------------------------------------

def _form():
    if request.form:
        return request.form
    return request.get_json(silent=True) or {}


def _token_response(payload):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _pkce_ok(verifier, challenge):
    if not isinstance(verifier, str) or not 43 <= len(verifier) <= 128:
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return secrets.compare_digest(digest, challenge)


@bp.post("/oauth/token")
def token():
    _throttle("oauth_tok")
    f = _form()
    grant_type = f.get("grant_type")
    now = utcnow()
    if grant_type == "authorization_code":
        row = db.session.get(OAuthCode, hash_token(f.get("code") or ""))
        if row is None or row.expires_at < now:
            raise OAuthError("invalid_grant", "Authorization code is invalid or expired")
        grant = db.session.get(McpGrant, row.grant_id)
        if row.used:
            # A code presented twice may have been stolen: disconnect the app.
            if grant is not None:
                revoke_grant(grant, now)
                db.session.commit()
            raise OAuthError("invalid_grant", "Authorization code was already used")
        row.used = True
        db.session.commit()
        if f.get("client_id") and f.get("client_id") != row.client_id:
            raise OAuthError("invalid_grant", "Code was issued to another client")
        if f.get("redirect_uri") and f.get("redirect_uri") != row.redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri does not match")
        if not _pkce_ok(f.get("code_verifier"), row.code_challenge):
            raise OAuthError("invalid_grant", "PKCE verification failed")
        if f.get("resource") and f.get("resource").rstrip("/") != row.resource:
            raise OAuthError("invalid_target", "resource does not match")
        user = db.session.get(User, row.user_id)
        problem = grant_problem(grant, user, now)
        if problem:
            raise OAuthError("invalid_grant", problem)
        out = issue_oauth_tokens(grant)
        db.session.commit()
        return _token_response(out)
    if grant_type == "refresh_token":
        tok = db.session.get(McpToken, hash_token(f.get("refresh_token") or ""))
        if tok is None or tok.kind != "refresh":
            raise OAuthError("invalid_grant", "Refresh token is invalid")
        grant = tok.grant
        if tok.expires_at is not None and tok.expires_at < now:
            raise OAuthError("invalid_grant", "Refresh token expired")
        if f.get("client_id") and grant.client_id and f.get("client_id") != grant.client_id:
            raise OAuthError("invalid_grant", "Refresh token was issued to another client")
        user = db.session.get(User, grant.user_id)
        problem = grant_problem(grant, user, now)
        if problem:
            raise OAuthError("invalid_grant", problem)
        # Claim the token atomically, so two refreshes at once can't both see it as unused.
        claimed = db.session.execute(
            db.update(McpToken).where(McpToken.token_hash == tok.token_hash, McpToken.replaced_at.is_(None))
            .values(replaced_at=now)).rowcount
        if not claimed:
            db.session.refresh(tok)
            grace = timedelta(seconds=current_app.config["MCP_REFRESH_GRACE_SECONDS"])
            if tok.replaced_at is None or now - tok.replaced_at > grace:
                # Reuse of a rotated refresh token long after rotation: assume theft and disconnect the app.
                revoke_grant(grant, now)
                db.session.commit()
                raise OAuthError("invalid_grant", "Refresh token was already used")
            # A retry or a parallel refresh within seconds of the first: hand out a fresh pair instead of
            # disconnecting the app.
        out = issue_oauth_tokens(grant)
        db.session.commit()
        return _token_response(out)
    raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token")


@bp.post("/oauth/revoke")
def revoke():
    f = _form()
    tok = db.session.get(McpToken, hash_token(f.get("token") or ""))
    if tok is not None:
        if tok.kind == "refresh":
            revoke_grant(tok.grant)
        else:
            db.session.delete(tok)
        db.session.commit()
    return _token_response({})
