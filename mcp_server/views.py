"""Interactive cards (MCP Apps, extension io.modelcontextprotocol/ui).

One built page, mcp_server/ui/dist/app.html, holds every card; it is served as ui://notes/app-<hash>.html so a new
build gets a new address and hosts never show a stale copy. A tool that can show a card carries
_meta.ui.resourceUri; when the call may show one (guard.Call.cards), its result adds structuredContent for the card
next to the same Markdown text every client gets. Clients without cards ignore the _meta and never receive
structuredContent, so they pay nothing.

Adding a card: a payload builder here, a component in ui/src/cards/ registered in ui/src/cards/index.js, and the tool
returning card_result(call, text, payload).
"""
import json
import logging
import re
import threading
from dataclasses import dataclass

from mcp.server.apps import APP_MIME_TYPE, EXTENSION_ID, Apps, ResourceCsp, client_supports_apps
from mcp.types import CallToolResult, TextContent

from app import mcp_views
from app import tasks as tasks_mod
from app.tasks import FENCE
from app.label_prefs import get_prefs
from app.models import Note, iso
from app.notes import WIKI_LINK
from app.services import notes as svc

log = logging.getLogger("notes.mcp")

PAYLOAD_VERSION = 1
MAX_CARD_CONTENT = 20_000  # same part size as get_note
SNIPPET = 180


@dataclass(frozen=True)
class Client:
    """What one request tells us about the AI app. ui: True/False when it declared its capabilities, else None
    (older stateless clients declare them only once, at initialize; the grant remembers that answer)."""
    ui: bool | None = None
    name: str | None = None
    version: str | None = None


def client_of(ctx):
    if ctx is None:
        return None
    try:
        caps = ctx.client_capabilities
        params = ctx.session.client_params
    except (AttributeError, LookupError, ValueError):
        return None
    info = getattr(params, "client_info", None) if params is not None else None
    return Client(ui=client_supports_apps(ctx) if caps is not None else None,
                  name=getattr(info, "name", None), version=getattr(info, "version", None))


# ---- the card page -------------------------------------------------------------

class Cards:
    """The registered card page and the _meta that links tools to it."""

    def __init__(self, flask_app):
        with flask_app.app_context():
            self.bundle = mcp_views.bundle()
            self.image_origin = mcp_views.image_origin()
        self.apps = Apps()
        self.uri = None
        if self.bundle is None:
            log.warning("Card bundle not built (mcp_server/ui/dist/app.html); AI apps get text only")
            return
        self.uri = f"ui://notes/app-{self.bundle['hash']}.html"
        self.apps.add_html_resource(
            self.uri, self.bundle["html"], name="notes-cards", title="Notes cards",
            description="Interactive cards for notes, checklists and search results",
            # No network at all; images only from where Notes serves uploads.
            csp=ResourceCsp(connect_domains=[], resource_domains=[self.image_origin]),
            prefers_border=True,
        )

    def meta(self, app_only=False):
        """_meta for a tool that shows a card (or, app_only, a card's own action hidden from the model)."""
        if self.uri is None:
            return None
        ui = {"resourceUri": self.uri}
        if app_only:
            ui["visibility"] = ["app"]
        return {"ui": ui}


def card_result(call, text, payload):
    """The tool's Markdown text, plus the card's data when this call may show a card."""
    if not call.cards or payload is None:
        return text
    call.view = payload["card"]
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          structured_content={"v": PAYLOAD_VERSION, **payload})


# ---- payloads --------------------------------------------------------------------

def label_colors(user, labels):
    """{label: colour name} for the labels shown, each taking its own colour or its nearest coloured parent's."""
    colors = get_prefs(user).get("colors") or {}
    if not colors:
        return {}
    out = {}
    for label in labels:
        key = label.strip().lower()
        while key:
            if key in colors:
                out[label] = colors[key]
                break
            key = key.rsplit("/", 1)[0] if "/" in key else ""
    return out


def _shared(call, n):
    if n.user_id == call.user.id:
        return None
    owner = (n.user.display_name or n.user.username) if n.user else "someone"
    return {"by": owner, "can_edit": n.permission_for(call.user) == "edit"}


def _edited(n):
    """When its title or text was last written in: the date people see (updated_at is the note's version)."""
    return iso(n.edited_at or n.updated_at)


def _base(call, n):
    m = n.settings_for(call.user) or n  # a collaborator's own labels, pin, colour, reminder
    return {
        "id": n.id, "title": (n.title or "").strip(), "updated_at": iso(n.updated_at), "edited_at": _edited(n),
        "labels": list(m.tags or []), "pinned": bool(m.pinned), "archived": bool(m.archived),
        "template": bool(n.is_template), "color": m.color or None, "reminder_at": iso(m.reminder_at),
        "shared": _shared(call, n), "link": f"{call.cfg['FRONTEND_URL']}/note/{n.id}?from=ai",
    }


def can_edit(call, n):
    return ("notes:write" in call.grant.scope_list and n.deleted_at is None and not svc.is_locked(n)
            and (n.user_id == call.user.id or n.permission_for(call.user) == "edit"))


def linked_notes(call, n, text):
    """{what a [[link]] in text points at, as written: that note's id}, for the links that lead to another note this
    connection may open. They are found like in the web app: by id or by title in any case, the newest note first.
    Locked notes are left out: an id for [[Their title]] would tell that there is a locked note with that title."""
    targets = {t.strip() for t in WIKI_LINK.findall(text)} - {""}
    if not targets:
        return {}
    titles = {t.lower() for t in targets}
    q = svc.accessible_query(call.user).filter(
        Note.id != n.id, Note.deleted_at.is_(None), Note.purged.is_(False), Note.locked.is_(False),
        Note.encrypted.is_(None))
    # Compared here, not by the database: SQLite only knows upper and lower case in English.
    ids = [i for i, title in q.with_entities(Note.id, Note.title)
           if i in targets or (title or "").strip().lower() in titles]
    found = {}
    for m in sorted(Note.query.filter(Note.id.in_(ids)), key=lambda m: m.edited_at or m.updated_at):
        if svc.in_labels(m, call.labels, call.user):
            found[m.title.strip().lower()] = found[m.id] = m.id
    return {t: found.get(t) or found[t.lower()] for t in targets if t in found or t.lower() in found}


def note_payload(call, n, offset=0, change=None):
    """The note card: the note (up to 20,000 characters from offset), what this call changed, and what the
    user may do with it from the card."""
    content = n.content or ""
    part = content[offset:offset + MAX_CARD_CONTENT]
    note = _base(call, n)
    note.update({"content": part, "offset": offset, "length": len(content),
                 "truncated": offset + len(part) < len(content), "in_trash": n.deleted_at is not None,
                 "links": linked_notes(call, n, part) if call.cards else {}})
    return {"card": "note", "note": note, "can_edit": can_edit(call, n), "change": change,
            "label_colors": label_colors(call.user, note["labels"]), "image_origin": mcp_views.image_origin()}


def _item(call, n):
    m = n.settings_for(call.user) or n  # a collaborator's own labels, pin, colour, reminder
    if svc.is_locked(n):
        return {"id": n.id, "locked": True, "title": "", "snippet": "", "labels": list(m.tags or []),
                "updated_at": iso(n.updated_at), "edited_at": _edited(n), "pinned": bool(m.pinned),
                "shared": _shared(call, n),
                "link": f"{call.cfg['FRONTEND_URL']}/note/{n.id}?from=ai"}
    text = plain_snippet(n.content or "")
    item = _base(call, n)
    item.update({"locked": False, "snippet": text,
                 "tasks": tasks_mod.counts(n.content or "")})
    return item


_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_WIKI = re.compile(r"\[\[([^\[\]\n|]+)(?:\|([^\[\]\n]*))?\]\]")  # [[Title]] or [[Title|shown text]]
_MARKER = re.compile(r"^\s*(?:>\s*)*(?:#{1,6}\s+|(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?)?")


def plain_snippet(content):
    """The start of a note as plain text: no Markdown marks, images, link targets or code fences."""
    out, size, fence = [], 0, False
    for line in content.split("\n"):
        if FENCE.match(line):
            fence = not fence
            continue
        if fence or re.match(r"^\s*(?:\|?\s*:?-{3,}|\|\s*:?-+:?\s*\|)", line):
            continue
        line = re.sub(r"<br\s*/?>", " ", line, flags=re.I)  # a table cell with several lines
        line = _WIKI.sub(lambda m: m.group(2) or m.group(1), line)
        line = tasks_mod.DUE.sub("", _MARKER.sub("", _LINK.sub(r"\1", _IMAGE.sub("", line))))
        line = re.sub(r"[*_`~]+", "", line.replace("|", " "))
        line = re.sub(r" (?=[,.;:!?])", "", re.sub(r"\s+", " ", line)).strip()  # ("rent 📅 2026-07-02, then")
        if line:
            out.append(line)
            size += len(line)
            if size > SNIPPET:
                break
    text = " · ".join(out)
    return text[:SNIPPET] + ("…" if len(text) > SNIPPET else "")


def list_payload(call, notes, heading, total=None, more=None):
    """A list of notes. more: the ui_list_notes arguments for the next page, or None."""
    items = [_item(call, n) for n in notes]
    labels = sorted({lab for it in items for lab in it["labels"]})
    return {"card": "list", "heading": heading, "items": items, "total": len(items) if total is None else total,
            "more": more, "can_write": "notes:write" in call.grant.scope_list,
            "label_colors": label_colors(call.user, labels)}


# ---- tasks and agenda -------------------------------------------------------------
# Both cards share one map of the notes they mention (id -> title, link, colour, labels, can_edit), so a note with ten
# items is sent once. Days are grouped in the card, in the person's own time zone.

def _note_ref(call, n):
    m = n.settings_for(call.user) or n  # a collaborator's own labels, pin, colour, reminder
    if svc.is_locked(n):  # a locked note's reminder still shows, but never its title
        return {"title": "", "locked": True, "link": f"{call.cfg['FRONTEND_URL']}/note/{n.id}?from=ai", "color": None,
                "labels": list(m.tags or []), "shared": _shared(call, n), "can_edit": False}
    return {"title": (n.title or "").strip(), "link": f"{call.cfg['FRONTEND_URL']}/note/{n.id}?from=ai",
            "color": m.color or None, "labels": list(m.tags or []), "shared": _shared(call, n),
            "can_edit": can_edit(call, n)}


def _refs(call, notes):
    refs = {}
    for n in notes:
        if n.id not in refs:
            refs[n.id] = _note_ref(call, n)
    return refs


def task_item(n, t):
    return {"note_id": n.id, "line": t["line"], "raw": t["raw"], "text": t["text"], "due": t["due"],
            "done": t["done"], "parent": t["parent_text"]}


def tasks_payload(call, rows, heading, today, total, filters=None, change=None):
    """The tasks card. rows: [(note, item)] already filtered and sorted; total: how many matched before the limit."""
    notes = [n for n, _ in rows]
    refs = _refs(call, notes)
    labels = sorted({lab for r in refs.values() for lab in r["labels"]})
    return {"card": "tasks", "heading": heading, "today": today, "items": [task_item(n, t) for n, t in rows],
            "notes": refs, "total": total, "filters": filters or {}, "change": change,
            "can_write": "notes:write" in call.grant.scope_list,
            "tasks_link": f"{call.cfg['FRONTEND_URL']}/tasks",
            "label_colors": label_colors(call.user, labels)}


MAX_AGENDA_EDITS = 200


def agenda_payload(call, start, end, reminders, edited, tasks, focus=None, change=None, more_late=0):
    """The agenda card for start..end: reminders, open tasks due in those days and notes created or edited. Reminders and
    tasks from before start are overdue ones, which the card shows above today; more_late: how many of them were left
    out. focus: a note id the card should point at (a reminder just set)."""
    edited = edited[:MAX_AGENDA_EDITS]
    refs = _refs(call, list(reminders) + list(edited) + [n for n, _ in tasks])
    labels = sorted({lab for r in refs.values() for lab in r["labels"]})
    return {
        "card": "agenda", "start": iso(start), "end": iso(end),
        "reminders": [{"note_id": n.id, "at": iso((n.settings_for(call.user) or n).reminder_at)} for n in reminders],
        "edits": [{"note_id": n.id, "at": _edited(n), "created_at": iso(n.created_at)} for n in edited],
        "tasks": [task_item(n, t) for n, t in tasks],
        "notes": refs, "focus": focus, "change": change, "more_late": more_late,
        "can_write": "notes:write" in call.grant.scope_list,
        "calendar_link": f"{call.cfg['FRONTEND_URL']}/calendar",
        "label_colors": label_colors(call.user, labels),
    }


def changed_lines(before, after):
    """[first, last] lines of after that differ from before (for highlighting an edit), or None."""
    a, b = (before or "").split("\n"), (after or "").split("\n")
    start = 0
    while start < len(a) and start < len(b) and a[start] == b[start]:
        start += 1
    if start == len(a) == len(b):
        return None
    end_a, end_b = len(a) - 1, len(b) - 1
    while end_a >= start and end_b >= start and a[end_a] == b[end_b]:
        end_a, end_b = end_a - 1, end_b - 1
    end = max(start, end_b)
    while start < end and not b[start].strip():  # blank lines around an edit aren't worth pointing at
        start += 1
    while end > start and not b[end].strip():
        end -= 1
    return [start, end]


# ---- remembering what the app can do at initialize --------------------------------
# Older clients (protocol 2025-xx) send their capabilities once, in initialize, and this server is stateless: a
# later tools/call carries none. So the answer is kept on the grant, keyed by the access token that asked.

def initialize_info(body):
    """Client from an initialize request body, or None."""
    if b'"initialize"' not in body:
        return None
    try:
        msg = json.loads(body)
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("method") != "initialize":
        return None
    params = msg.get("params") or {}
    caps = params.get("capabilities") or {}
    ext = (caps.get("extensions") or {}).get(EXTENSION_ID)
    mimes = ext.get("mimeTypes") if isinstance(ext, dict) else None
    info = params.get("clientInfo") or {}
    return Client(ui=isinstance(mimes, list) and APP_MIME_TYPE in mimes,
                  name=str(info.get("name") or "")[:120] or None, version=str(info.get("version") or "")[:60] or None)


def remember_initialize(flask_app, token, client):
    def work():
        from app.extensions import db
        from app.mcp_auth import verify_access_token
        from .guard import _remember_client
        try:
            with flask_app.app_context():
                grant, _user = verify_access_token(token)
                if grant is None:
                    return
                _remember_client(grant, client)
                db.session.commit()
        except Exception:  # never let bookkeeping break a connection
            log.exception("Could not record the AI app's capabilities")
    threading.Thread(target=work, daemon=True, name="mcp-initialize").start()
