"""What people share in a custom module, for others on this server to take a copy of (permission "gallery").

An item belongs to the module that it was shared in: only that module's calls see it, for people who have the module on
and allowed this. The server knows its title, description, kind, languages and size. Its card (what the module draws it
from in a list) and its content (the thing itself) are the module's own JSON: nothing here looks into them, and nothing
here knows what a module calls its things.

Methods (rpc.py):
  gallery.list    {kind?, query?, mine? (false), sort? ("popular" or "new"), limit? (24, up to 60), offset?} -> {items,
                  total}, without their content. mine: only what this person shared, with what an admin hid of it
  gallery.get     {id} -> {item}, with its content
  gallery.take    {id} -> {takes}: this person took a copy. One's own isn't counted
  gallery.remove  {id} -> {removed: true}: one's own. The copies others have stay with them. Of what an admin hid, admins
                  keep the title, the description and the reports: shared again under its key it is still hidden
Sharing and reporting aren't methods. The app asks the person in a window of its own, and then sends it here:
  POST /api/ext/<module id>/gallery  {id?, key?, kind, title, title_localized?, description?, description_localized?,
                  languages?, card?, content} -> {shared: {id, revision, hidden?}}, hidden only when an admin hid it; with the id
                  of one's own it takes the place of what is there. key: the module's own name for it. What this person
                  shared under the same one is never there twice, also when the answer got lost the first time, or from two
                  pages that were open
  POST /api/ext/<module id>/gallery/<item id>/report  {reason?} -> {reported: true}
An item: {id, kind, title, description, both with their _localized if there are any, languages (that of title first), card,
author (a name), mine, takes, revision, size (bytes: card and content), made_with (the module's version), created_at,
updated_at, hidden (only there when an admin hid it: then only the author and admins see it)}.
Codes: gone (404), not_yours (403), too_big (413), gallery_full (409), rate_limited (429, more than SHARES_A_DAY).
"""
import json
import re
import unicodedata
import uuid
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from ...extensions import db, write_lock
from ...marketplace import _page_args
from ...models import ModuleAudit, ModuleGalleryItem, ModuleGalleryReport, User, iso, utcnow
from ...utils import admin_required
from . import MAX_LANGUAGES, TAG_RE
from .errors import RpcError
from .params import _flag, _int, _text

bp = Blueprint("module_gallery", __name__, url_prefix="/api")

KIND_RE = re.compile(r"[a-z][a-z0-9-]{0,19}")
KEY_RE = re.compile(r"[\w-]{1,64}", re.ASCII)
MAX_TITLE = 80
MAX_DESCRIPTION = 500
MAX_REASON = 500
MAX_CARD_KB = 6
MAX_CONTENT_KB = 300
# What one person may have in one module's gallery, and how often they may share in it. (All of it together: MODULE_GALLERY_MB.)
MAX_ITEMS = 50
SHARES_A_DAY = 20


# ---- Reading ----------------------------------------------------------------------------------------------------------

def folded(text):
    """Text as it is looked for: in lower case, and with the wide letters of Chinese and Japanese keyboards as plain ones."""
    return unicodedata.normalize("NFKC", text.replace("\0", "")).lower()


def _with_words(items, query):
    """Those with every word of query in a title or description, in whichever language."""
    for word in folded(query or "").split()[:10]:
        items = items.filter(ModuleGalleryItem.search.contains(word, autoescape=True))
    return items


def _with_author(items):
    return items.options(db.joinedload(ModuleGalleryItem.author).load_only(User.username, User.display_name))


def _view(item, user):
    return {
        "id": item.id, "kind": item.kind, "title": item.title, "description": item.description, **json.loads(item.said_json),
        "languages": json.loads(item.languages_json), "card": json.loads(item.card_json),
        "author": item.author.display_name or item.author.username, "mine": item.author_id == user.id,
        "takes": item.takes, "revision": item.revision, "size": item.size, "made_with": item.made_with,
        "created_at": iso(item.created_at), "updated_at": iso(item.updated_at), **({"hidden": True} if item.hidden else {}),
    }


def _find(user, module_id, item_id, *options):
    """One of this module's that this person may see."""
    if not isinstance(item_id, str) or not item_id:
        raise RpcError("\"id\" must be one from the gallery")
    item = db.session.get(ModuleGalleryItem, item_id, options=options)
    if item is None or item.module_id != module_id or not item.size:
        raise _gone()
    if item.hidden and item.author_id != user.id and not user.is_admin:
        raise _gone()
    return item


def _own(user, module_id, item_id):
    item = _find(user, module_id, item_id)
    if item.author_id != user.id:
        raise RpcError("Only the author can edit this", 403, code="not_yours")
    return item


def _there():
    """Those that are shared. (One that an admin hid and its author took out has nothing in it any more: see m_remove.)"""
    return ModuleGalleryItem.query.filter(ModuleGalleryItem.size > 0)


def _gone():
    return RpcError("No longer shared", 404, code="gone")


def export(user):
    """{module id: [what this person shared in it]}, with the content, for their export."""
    out = {}
    for item in _there().filter_by(author_id=user.id).options(db.undefer(ModuleGalleryItem.content_json)) \
            .order_by(ModuleGalleryItem.module_id, ModuleGalleryItem.created_at):
        out.setdefault(item.module_id, []).append({**_view(item, user), "content": json.loads(item.content_json)})
    return out


# ---- Methods ----------------------------------------------------------------------------------------------------------

def m_list(user, p, ctx):
    limit, offset = _int(p, "limit", 24, 1, 60), _int(p, "offset", 0, 0, 100000)
    kind, sort = _text(p, "kind", 20), p.get("sort", "popular")
    if sort not in ("popular", "new"):
        raise RpcError("\"sort\" must be popular or new")
    items = _with_words(_there().filter_by(module_id=ctx["module_id"]), _text(p, "query", 100))
    items = items.filter_by(author_id=user.id) if _flag(p, "mine") else items.filter_by(hidden=False)
    if kind:
        items = items.filter_by(kind=kind)
    total = items.count()
    # (The id settles what is left, so that nothing is on two pages, or on none.)
    order = [ModuleGalleryItem.updated_at.desc(), ModuleGalleryItem.id]
    if sort == "popular":
        order.insert(0, ModuleGalleryItem.takes.desc())
    found = _with_author(items).order_by(*order).offset(offset).limit(limit).all()
    ctx["count"] = len(found)
    return {"items": [_view(i, user) for i in found], "total": total}


def m_get(user, p, ctx):
    # (All of it at once: it may be deleted at this very moment.)
    item = _find(user, ctx["module_id"], p.get("id"), db.joinedload(ModuleGalleryItem.author),
                 db.undefer(ModuleGalleryItem.content_json))
    ctx["count"] = 1
    return {"item": {**_view(item, user), "content": json.loads(item.content_json)}}


def m_take(user, p, ctx):
    item = _find(user, ctx["module_id"], p.get("id"))
    if item.author_id != user.id:
        # Added up by the database: two people at the same moment would otherwise count as one.
        ModuleGalleryItem.query.filter_by(id=item.id).update({"takes": ModuleGalleryItem.takes + 1})
        ctx["count"] = 1
    takes = item.takes
    db.session.commit()
    return {"takes": takes}


def m_remove(user, p, ctx):
    write_lock()  # so that nobody hides it before this is saved
    item = _own(user, ctx["module_id"], p.get("id"))
    if item.hidden:
        # Or it would only have to be shared anew for all to see it again, and what they reported would be gone.
        item.card_json, item.content_json, item.size = "{}", "null", 0
    else:
        db.session.delete(item)
    db.session.commit()
    ctx["count"] = 1
    return {"removed": True}


METHODS = {
    "gallery.list": (m_list, "gallery", "read"),
    "gallery.get": (m_get, "gallery", "read"),
    "gallery.take": (m_take, "gallery", "store"),
    "gallery.remove": (m_remove, "gallery", "store"),
}


# ---- Sharing and reporting (the app's windows) ------------------------------------------------------------------------

def _said(body, key, limit):
    """A text people read, as {key: text}, with what it is in other languages under "<key>_localized" if that was sent."""
    def check(v, what):
        if not isinstance(v, str) or len(v.strip()) > limit:
            raise RpcError(f"{what} must be text of up to {limit} characters")
        return v.replace("\0", "").strip()

    texts = body.get(f"{key}_localized") or {}
    if not isinstance(texts, dict) or len(texts) > MAX_LANGUAGES or not all(map(TAG_RE.fullmatch, texts)):
        raise RpcError(f"\"{key}_localized\" must hold up to {MAX_LANGUAGES} texts, like {{\"ja\": \"...\"}}")
    texts = {tag: check(text, f"\"{tag}\" in \"{key}_localized\"") for tag, text in texts.items()}
    texts = {tag: text for tag, text in texts.items() if text}
    return {key: check(body.get(key) or "", f"\"{key}\""), **({f"{key}_localized": texts} if texts else {})}


def _json(value, key, limit_kb, too_big):
    """The module's own JSON as it is kept, and its size in bytes."""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(text.encode())
    except (ValueError, RecursionError):
        raise RpcError(f"\"{key}\" must be plain JSON") from None
    if size > limit_kb * 1024:
        raise RpcError(too_big, 413, code="too_big", size=size, limit=limit_kb * 1024)
    return text, size


def _languages(v):
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_LANGUAGES or not all(isinstance(t, str) and TAG_RE.fullmatch(t) for t in v):
        raise RpcError(f"\"languages\" must list up to {MAX_LANGUAGES} languages, like [\"en\", \"ja\"]")
    return list(dict.fromkeys(v))


def share(user, body, ctx):
    """Share something, or what takes the place of one's own there: who took that keeps their copy. Its takes and reports
    stay, and it stays hidden if an admin hid it."""
    mid = ctx["module_id"]
    title, description = _said(body, "title", MAX_TITLE), _said(body, "description", MAX_DESCRIPTION)
    title["title"] = " ".join(title["title"].split())
    if not title["title"]:
        raise RpcError("Add a title")
    kind = body.get("kind")
    if not isinstance(kind, str) or not KIND_RE.fullmatch(kind):
        raise RpcError("\"kind\" must be up to 20 of a-z, 0-9 and -, starting with a letter")
    key = body.get("key")
    if key is not None and not (isinstance(key, str) and KEY_RE.fullmatch(key)):
        raise RpcError("\"key\" must be up to 64 of a-z, A-Z, 0-9, _ and -")
    languages = _languages(body.get("languages"))
    card = body.get("card")
    if card is not None and not isinstance(card, dict):
        raise RpcError("\"card\" must be an object")
    if body.get("content") is None:
        raise RpcError("\"content\" is missing")
    card, card_size = _json(card or {}, "card", MAX_CARD_KB, f"\"card\" can have up to {MAX_CARD_KB} KB")
    content, size = _json(body["content"], "content", MAX_CONTENT_KB, f"Too large: the limit is {MAX_CONTENT_KB} KB")
    size += card_size
    texts = [t for said in (title, description) for v in said.values() for t in (v.values() if isinstance(v, dict) else [v])]

    write_lock()  # what is counted from here on is still so when this is saved
    own_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"{user.id}/{mid}/{key}")) if key else None
    item = _own(user, mid, body["id"]) if body.get("id") is not None else own_id and db.session.get(ModuleGalleryItem, own_id)
    _check_room(user, mid, item, size)
    now = utcnow()
    if item is None:
        item = ModuleGalleryItem(id=own_id, module_id=mid, author_id=user.id, created_at=now)
        db.session.add(item)
    else:
        item.revision += 1
    item.kind, item.title, item.description = kind, title.pop("title"), description.pop("description")
    item.said_json = json.dumps({**title, **description}, ensure_ascii=False)
    item.languages_json = json.dumps(languages)
    item.search = "\n".join(folded(t) for t in texts if t)
    item.card_json, item.content_json, item.size = card, content, size
    item.made_with, item.updated_at = ctx["version"], now
    # Written down together with the item, so that the next one counts it (_check_room).
    db.session.add(ModuleAudit(user_id=user.id, module_id=mid, version=ctx["version"], method="gallery.share", kind="store",
                               outcome="ok", count=1))
    ctx["audited"] = True
    db.session.flush()
    # (Once it is saved, it may be deleted.)
    shared = {"id": item.id, "revision": item.revision, **({"hidden": True} if item.hidden else {})}
    db.session.commit()
    return {"shared": shared}


def _check_room(user, module_id, item, size):
    """RpcError when this person can't share something of this size now. item: what it takes the place of, or None."""
    today = ModuleAudit.query.filter(
        ModuleAudit.user_id == user.id, ModuleAudit.module_id == module_id, ModuleAudit.method == "gallery.share",
        ModuleAudit.outcome == "ok", ModuleAudit.created_at > utcnow() - timedelta(days=1)).count()
    if today >= SHARES_A_DAY:
        raise RpcError(f"You can only share {SHARES_A_DAY} times a day", 429, code="rate_limited")
    there = _there().filter_by(module_id=module_id)
    if not (item and item.size) and there.filter_by(author_id=user.id).count() >= MAX_ITEMS:
        raise RpcError("Sharing limit reached. Stop sharing one first.", 409, code="gallery_full")
    used = there.with_entities(db.func.coalesce(db.func.sum(ModuleGalleryItem.size), 0)).scalar()
    if used - (item.size if item else 0) + size > current_app.config["MODULE_GALLERY_MB"] * 1024 * 1024:
        raise RpcError("The gallery is full. Contact an admin.", 409, code="gallery_full")


def report(user, item_id, body, ctx):
    """Reported until an admin dismisses it: once for each person, with what they said last."""
    write_lock()  # so that two at once don't both find none there
    item = _find(user, ctx["module_id"], item_id)
    reason = (_text(body, "reason") or "").replace("\0", "").strip()[:MAX_REASON]
    mine = db.session.get(ModuleGalleryReport, (item.id, user.id))
    if mine is None:
        db.session.add(ModuleGalleryReport(item_id=item.id, user_id=user.id, reason=reason))
    elif reason:
        mine.reason = reason
    db.session.commit()
    ctx["count"] = 1
    return {"reported": True}


# ---- Admins (Admin › Marketplace) -------------------------------------------------------------------------------------

def _names():
    """{module id: its name, and that in other languages if it has one}, of those installed now."""
    from . import active_packages

    manifests = {mid: row.manifest for mid, row in active_packages().items()}
    return {mid: {k: m[k] for k in ("name", "name_localized") if k in m} for mid, m in manifests.items()}


def _admin_view(item, admin, names):
    mid = item.module_id
    return {**_view(item, admin), "hidden": item.hidden, "module": {"id": mid, "name": mid, **names.get(mid, {})},
            "report_count": len(item.reports), "reports": [r.to_dict() for r in item.reports[:20]]}


def _for_admin(item_id):
    item = db.session.get(ModuleGalleryItem, item_id)
    if item is None:
        raise _gone()
    return item


@bp.get("/admin/module-gallery")
@admin_required
def admin_list(admin):
    """What is shared in all modules, newest first, or only what was reported (reported=1) and what is or isn't hidden
    (hidden=1 or 0)."""
    page, per_page = _page_args()
    items = _with_words(ModuleGalleryItem.query, request.args.get("q"))
    if request.args.get("reported", "").lower() in ("1", "true"):
        items = items.filter(ModuleGalleryItem.reports.any())
    if request.args.get("hidden") in ("0", "1"):
        items = items.filter_by(hidden=request.args["hidden"] == "1")
    total = items.count()
    found = (_with_author(items).options(db.selectinload(ModuleGalleryItem.reports))
             .order_by(ModuleGalleryItem.updated_at.desc(), ModuleGalleryItem.id)
             .offset((page - 1) * per_page).limit(per_page).all())
    names = _names()
    return jsonify({"items": [_admin_view(i, admin, names) for i in found], "total": total, "page": page,
                    "per_page": per_page})


@bp.patch("/admin/module-gallery/<item_id>")
@admin_required
def admin_update(admin, item_id):
    """Hide it from everyone but its author and admins, or show it again ({"hidden": true|false}); dismiss what people
    reported ({"clear_reports": true}). Both can come together."""
    data = request.get_json(silent=True) or {}
    write_lock()  # so that nobody deletes it before this is saved
    item = _for_admin(item_id)
    if "hidden" in data:
        item.hidden = _flag(data, "hidden")
    if _flag(data, "clear_reports"):
        item.reports = []
    now = _admin_view(item, admin, _names())
    db.session.commit()
    return jsonify(now)


@bp.delete("/admin/module-gallery/<item_id>")
@admin_required
def admin_delete(admin, item_id):
    db.session.delete(_for_admin(item_id))
    db.session.commit()
    return jsonify({"ok": True})
