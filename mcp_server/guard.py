"""Per-call checks for MCP tools: who is calling, scopes, switches, rate limits, audit, confirmations."""
import contextvars
import hashlib
import json
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta

import anyio
from itsdangerous import BadSignature, URLSafeTimedSerializer
from mcp.server.auth.middleware.auth_context import get_access_token
from flask import current_app
from mcp.server.mcpserver.exceptions import ToolError

from app.extensions import db
from app import mcp_views, modules
from app.mcp_auth import grant_problem, mcp_globally_enabled, touch_grant
from app.models import McpAudit, McpGrant, User, utcnow
from app.utils import APIError

client_ip_var = contextvars.ContextVar("client_ip", default=None)
log = logging.getLogger("notes.mcp")

SCOPE_FOR = {"read": "notes:read", "write": "notes:write", "trash": "notes:trash", "share": "notes:share"}
SCOPE_WORDS = {"notes:read": "read your notes", "notes:write": "create and edit notes",
               "notes:trash": "move notes to the trash", "notes:share": "share notes with people"}
CONFIRM_SECONDS = 300


class Refused(ToolError):
    """An error whose message says a title, a text, a label or a name. The activity log keeps none of those, not even for
    a note that is deleted later, so it gets log instead: the reason alone."""

    def __init__(self, message, log):
        super().__init__(message)
        self.log = log


def reason(error):
    """What the activity log says about an error, and what the app is told, are the same thing except for Refused."""
    return getattr(error, "log", None) or getattr(error, "message", None) or str(error)


def not_allowed(scope):
    return (f"This connection isn't allowed to {SCOPE_WORDS[scope]}. The user can reconnect the app and turn on "
            f"\"{SCOPE_WORDS[scope].capitalize()}\".")


class Call:
    """What a tool gets: the user, the grant, and places to record what it touched."""

    def __init__(self, user, grant, cfg, cards=False):
        self.user, self.grant, self.cfg = user, grant, cfg
        self.note_ids, self.count, self.summary, self.outcome = {}, 0, None, "ok"
        # Labels this connection is limited to (None: every note the user can see). Never empty: see make_runner.
        self.labels = grant.label_limit
        # The confirm_token this call was made with, spent once the call has done its work (see check_confirm). outdated:
        # it came with one for a preview that isn't true any more.
        self.confirmed, self.outdated = None, False
        # cards: this call may return an interactive card (every switch is on and the app can show it).
        # view: the card it returned, recorded in the audit log.
        self.cards, self.view = cards, None
        self._modules = None

    @property
    def source(self):
        return self.grant.name if self.grant.kind == "oauth" else f"{self.grant.name} (access token)"

    def module_on(self, module_id):
        """Whether a switchable feature module (app/modules/__init__.py) is on for this user."""
        if self._modules is None:
            self._modules = modules.effective(self.user)
        return self._modules.get(module_id, {"enabled": True})["enabled"]

    def allows(self, scope):
        return scope in self.grant.scope_list

    def touched(self, *ids):
        """The notes this call is about: the activity log keeps the first 50, so people can see their titles there."""
        self.note_ids.update(dict.fromkeys(ids))


def _audit(user_id, grant, tool, kind, outcome, call=None, summary=None, ip=None, started=None):
    """Record the call (and the grant's "last used", already set on the session) in one commit."""
    ms = int((time.monotonic() - started) * 1000) if started else None
    summary = (summary or (call.summary if call else None) or "")[:255] or None
    db.session.add(McpAudit(
        user_id=user_id, grant_id=grant.id if grant else None, client_name=grant.name if grant else None,
        tool=tool, kind=kind, outcome=outcome,
        note_ids=json.dumps(list(call.note_ids)[:50]) if call and call.note_ids else None,
        count=(call.count or len(call.note_ids)) if call else 0,
        summary=summary, ip=ip, duration_ms=ms, view=call.view if call else None, created_at=utcnow()))
    db.session.commit()
    if current_app.config.get("MCP_ACCESS_LOG", True):
        line = "tool=%s kind=%s grant=%s user=%s outcome=%s ms=%s"
        args = (tool, kind, grant.id if grant else "-", user_id, outcome, ms if ms is not None else "-")
        if outcome == "error":
            log.warning(line + " error=%r", *args, summary)
        else:
            log.info(line, *args)


# ---- rate limits -------------------------------------------------------------
# The MCP server runs as one process, so per-grant locks and counters in memory are exact. Reads only touch the
# in-memory counter; changes also check the audit log (indexed by grant and time) while holding the grant's lock,
# so two calls at once can't both slip under a limit.

_mutex = threading.Lock()
_grant_locks = defaultdict(threading.Lock)
_recent_calls = defaultdict(deque)


def grant_lock(grant_id):
    with _mutex:
        return _grant_locks[grant_id]


def _take_call_slot(grant_id, limit, now=None):
    """Count one call against the per-minute limit. False if the limit is reached (nothing counted)."""
    now = time.monotonic() if now is None else now
    with _mutex:
        q = _recent_calls[grant_id]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def reset_limits():
    """For tests."""
    with _mutex:
        _recent_calls.clear()


def _rate_limited(cfg, grant, tool, kind, now, extra=0):
    """Return (message, retry seconds) if this call would exceed a limit, else None."""
    if not _take_call_slot(grant.id, cfg["MCP_CALLS_PER_MINUTE"]):
        return "Too many requests: limit is {} calls a minute".format(cfg["MCP_CALLS_PER_MINUTE"]), 60
    q = McpAudit.query.filter(McpAudit.grant_id == grant.id)
    minute = now - timedelta(minutes=1)
    if kind != "read":
        writes = q.filter(McpAudit.kind != "read", McpAudit.outcome == "ok")
        if writes.filter(McpAudit.created_at > minute).count() >= cfg["MCP_WRITES_PER_MINUTE"]:
            return "Too many changes: limit is {} a minute".format(cfg["MCP_WRITES_PER_MINUTE"]), 60
        if writes.filter(McpAudit.created_at > now - timedelta(days=1)).count() >= cfg["MCP_WRITES_PER_DAY"]:
            return "Daily limit of {} changes reached".format(cfg["MCP_WRITES_PER_DAY"]), 3600
    if tool == "trash_note":
        hour = q.filter(McpAudit.tool == "trash_note", McpAudit.outcome == "ok",
                        McpAudit.created_at > now - timedelta(hours=1))
        done = hour.with_entities(db.func.coalesce(db.func.sum(McpAudit.count), 0)).scalar()
        if done + extra > cfg["MCP_TRASH_PER_HOUR"]:
            return "At most {} notes an hour can be moved to the trash".format(cfg["MCP_TRASH_PER_HOUR"]), 3600
    if tool == "upload_image":
        n = q.filter(McpAudit.tool == "upload_image", McpAudit.outcome == "ok",
                     McpAudit.created_at > now - timedelta(hours=1)).count()
        if n >= cfg["MCP_UPLOADS_PER_HOUR"]:
            return "At most {} uploads an hour".format(cfg["MCP_UPLOADS_PER_HOUR"]), 3600
    return None


def _remember_client(grant, client):
    """Keep what the AI app said about itself (can it show cards, its name and version) on the grant."""
    if client is None:
        return
    if client.ui is not None and grant.ui_capable != client.ui:
        grant.ui_capable = client.ui
    if client.name and (grant.client_name, grant.client_version) != (client.name, client.version):
        grant.client_name, grant.client_version = client.name[:120], (client.version or "")[:60] or None


def make_runner(flask_app):
    async def run(tool, kind, fn, extra=0, client=None):
        """Run fn(call) in a worker thread inside the Flask app context, with every check around it.

        client: what this request says about the AI app (views.Client), used to decide whether the call may
        return an interactive card. Tools named ui_* are the cards' own actions and need cards to be on."""
        token = get_access_token()
        if token is None or not token.claims or "grant_id" not in token.claims:
            raise ToolError("Not signed in")
        grant_id = token.claims["grant_id"]
        ip = client_ip_var.get()

        def work():
            with flask_app.app_context():
                cfg = flask_app.config
                grant = db.session.get(McpGrant, grant_id)
                user = db.session.get(User, grant.user_id) if grant else None
                problem = grant_problem(grant, user)
                if problem:
                    raise ToolError(problem)
                if not mcp_globally_enabled():
                    raise ToolError("AI app access is turned off on this Notes server.")
                if not user.mcp_enabled:
                    raise ToolError("AI app access is turned off in this user's Notes settings "
                                    "(Settings > AI apps > Allow AI apps).")
                started = time.monotonic()
                scope = SCOPE_FOR[kind]
                if scope not in grant.scope_list:
                    _audit(user.id, grant, tool, kind, "denied", summary=f"missing {scope}", ip=ip, started=started)
                    raise ToolError(not_allowed(scope))
                module_id = modules.TOOL_MODULE.get(tool)
                if module_id and not modules.enabled(user, module_id):
                    _audit(user.id, grant, tool, kind, "denied", summary=f"module {module_id} is off", ip=ip,
                           started=started)
                    raise ToolError(f"{modules.MODULES[module_id].name} is turned off in this user's Notes "
                                    f"settings (Settings > Features), so this tool isn't available.")
                if grant.label_limit == []:
                    _audit(user.id, grant, tool, kind, "denied", summary="label limit unreadable", ip=ip,
                           started=started)
                    raise ToolError("This connection is limited to some of the user's labels, but which ones can't be "
                                    "read any more, so it sees nothing. The user can choose them again in Notes "
                                    "(Settings > AI apps).")
                # Changes for one grant run one at a time, so their limit checks can't race.
                lock = grant_lock(grant.id) if kind != "read" else None
                if lock is not None:
                    lock.acquire()
                try:
                    now = utcnow()
                    limited = _rate_limited(cfg, grant, tool, kind, now, extra)
                    if limited:
                        _audit(user.id, grant, tool, kind, "limited", summary=limited[0], ip=ip, started=started)
                        raise ToolError(f"{limited[0]}. Try again in about {limited[1] // 60 or 1} minute(s).")
                    touch_grant(grant, ip, commit=False)
                    _remember_client(grant, client)
                    capable = client.ui if client is not None and client.ui is not None else grant.ui_capable
                    call = Call(user, grant, cfg, cards=bool(capable) and mcp_views.enabled_for(user, grant))
                    if tool.startswith("ui_"):
                        if not mcp_views.enabled_for(user, grant):
                            _audit(user.id, grant, tool, kind, "denied", summary="cards are off", ip=ip,
                                   started=started)
                            raise ToolError("Interactive cards are turned off for this connection. "
                                            "Use the regular tools instead.")
                        # Only a card calls these, so this app shows cards.
                        grant.ui_capable = True
                        call.cards = True
                    try:
                        result = fn(call)
                    except ToolError as e:
                        db.session.rollback()
                        _audit(user.id, grant, tool, kind, "error", call, summary=reason(e), ip=ip, started=started)
                        raise
                    except (APIError, OverflowError) as e:
                        # (OverflowError: an id, a cursor or a date further out than the database can count)
                        message = e.message if isinstance(e, APIError) else "A number or date in this call is too large"
                        db.session.rollback()
                        _audit(user.id, grant, tool, kind, "error", call, summary=message, ip=ip, started=started)
                        raise ToolError(message)
                    except Exception:
                        db.session.rollback()
                        log.exception("MCP tool %s failed", tool)
                        _audit(user.id, grant, tool, kind, "error", call, summary="internal error", ip=ip,
                               started=started)
                        raise
                    if call.confirmed:
                        _spend(call.confirmed)
                    _audit(user.id, grant, tool, kind, call.outcome, call, ip=ip, started=started)
                    return result
                finally:
                    if lock is not None:
                        lock.release()

        # The app context's teardown removes the thread's SQLAlchemy session.
        return await anyio.to_thread.run_sync(work)

    return run


# ---- confirmation tokens -----------------------------------------------------

_spent = {}  # tokens that did their work: {id: when it is too old to be sent again} (one process, so memory will do)


def _spend(token_id):
    now = time.monotonic()
    with _mutex:
        for old in [t for t, until in _spent.items() if until < now]:
            del _spent[old]
        _spent[token_id] = now + CONFIRM_SECONDS


def _serializer(flask_app):
    return URLSafeTimedSerializer(flask_app.config["SECRET_KEY"], salt="mcp-confirm")


def _digest(tool, args):
    return hashlib.sha256(json.dumps([tool, args], sort_keys=True, default=str).encode()).hexdigest()[:32]


def confirm_token(flask_app, call, tool, args, shown=None):
    return _serializer(flask_app).dumps({"g": call.grant.id, "h": _digest(tool, args), "s": _digest(tool, shown),
                                         "n": secrets.token_urlsafe(6)})


def check_confirm(flask_app, call, tool, args, token, shown=None):
    """True if token confirms exactly this call: same grant, tool and arguments, under 5 minutes old, not used yet.

    shown: what the preview named (say, the ids of the notes a search found). If that is something else by now the
    answer is False, so the tool shows a new preview: nobody has agreed to this one."""
    if not token:
        return False
    try:
        data = _serializer(flask_app).loads(token, max_age=CONFIRM_SECONDS)
    except BadSignature:
        raise ToolError("confirm_token is invalid or older than 5 minutes. Call again without it to get a new "
                        "preview, and confirm with the user.")
    if data.get("g") != call.grant.id or data.get("h") != _digest(tool, args):
        raise ToolError("confirm_token does not match these arguments. Call again without it to get a new preview.")
    if data.get("n") in _spent:
        raise ToolError("That confirm_token was used already and its change was made. To do it again, call without it "
                        "to get a new preview, and confirm with the user.")
    if data.get("s") != _digest(tool, shown):
        call.outdated = True
        return False
    call.confirmed = data["n"]
    return True


def needs_confirmation(call, preview, token):
    call.outcome, call.summary = "confirm", "asked to confirm"
    outdated = "This is no longer what the last preview said. " if call.outdated else ""
    return (f"Nothing has changed yet. {outdated}{preview}\n\nShow this to the user and ask them to confirm. "
            f"If they agree, call this tool again with the same arguments and confirm_token=\"{token}\" "
            f"(valid for 5 minutes).")
