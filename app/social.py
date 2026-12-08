"""Graph view data, public notebooks and note comments."""
import re
import threading
import time
from collections import defaultdict, deque

from flask import Blueprint, current_app, jsonify, request

from .extensions import db
from .models import Note, NoteComment, Notebook, User, iso, utcnow
from .notes import WIKI_LINK, _accessible_query, _get_note, _touch
from .utils import APIError, client_ip, login_required, parse_dt

bp = Blueprint("social", __name__, url_prefix="/api")


def _has_label(tags, label):
    lo = label.lower()
    return any(t.lower() == lo or t.lower().startswith(lo + "/") for t in tags)


# ---- graph -----------------------------------------------------------------

@bp.get("/graph")
@login_required
def graph(user):
    q = _accessible_query(user).filter(Note.deleted_at.is_(None), Note.encrypted.is_(None))
    if request.args.get("include_archived", "false").lower() not in ("1", "true"):
        q = q.filter(Note.archived.is_(False))
    notes = q.order_by(Note.updated_at.desc()).limit(5000).all()
    by_id = {n.id: n for n in notes}
    by_title = {}
    for n in notes:  # newest first, so the first one seen wins
        if n.title:
            by_title.setdefault(n.title.strip().lower(), n)
    label = (request.args.get("label") or "").strip()
    shown = [n for n in notes if not label or _has_label(n.tags, label)]
    shown_ids = {n.id for n in shown}

    edges, unresolved, seen = [], [], set()
    out_deg, in_deg = defaultdict(int), defaultdict(int)
    for n in shown:
        for raw in WIKI_LINK.findall(n.content or ""):
            key = raw.strip()
            target = by_id.get(key.lower()) or by_id.get(key) or by_title.get(key.lower())
            if target is None:
                unresolved.append({"source": n.id, "title": key})
                continue
            if target.id == n.id or target.id not in shown_ids or (n.id, target.id) in seen:
                continue
            seen.add((n.id, target.id))
            edges.append({"source": n.id, "target": target.id})
            out_deg[n.id] += 1
            in_deg[target.id] += 1
    nodes = [{"id": n.id, "title": n.title, "tags": n.tags, "color": n.color, "updated_at": iso(n.updated_at),
              "links_out": out_deg[n.id], "links_in": in_deg[n.id]} for n in shown]
    return jsonify({"nodes": nodes, "edges": edges, "unresolved": unresolved[:1000]})


# ---- public notebooks (owner side) -----------------------------------------

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:80].strip("-") or "notebook"


def _notebook_url(user, nb):
    return f"{current_app.config['FRONTEND_URL']}/u/{user.username}/{nb.slug}"


def _notebook_notes(nb):
    like = "%" + nb.label.lower().replace("%", r"\%").replace("_", r"\_") + "%"
    candidates = Note.query.filter(
        Note.user_id == nb.user_id, Note.deleted_at.is_(None), Note.purged.is_(False), Note.encrypted.is_(None),
        Note.locked.is_(False), Note.archived.is_(False), db.func.lower(Note.tags_json).like(like, escape="\\"),
    ).order_by(Note.pinned.desc(), Note.updated_at.desc()).all()
    return [n for n in candidates if _has_label(n.tags, nb.label)]


def _nb_dict(nb, count=None):
    return {
        "id": nb.id, "label": nb.label, "slug": nb.slug, "title": nb.title, "description": nb.description,
        "url": _notebook_url(nb.owner, nb),
        "note_count": len(_notebook_notes(nb)) if count is None else count,
        "published_at": iso(nb.published_at), "updated_at": iso(nb.updated_at),
    }


def _clean_slug(value):
    slug = (value or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise APIError("slug may only use a-z, 0-9 and '-' (max 80 characters)")
    return slug


@bp.get("/notebooks")
@login_required
def list_notebooks(user):
    return jsonify({"notebooks": [_nb_dict(nb) for nb in user.notebooks.order_by(Notebook.published_at.desc())]})


@bp.post("/notebooks")
@login_required
def publish_notebook(user):
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()[:64]
    if not label:
        raise APIError("label is required")
    slug = _clean_slug(data["slug"]) if data.get("slug") else slugify(label)
    if user.notebooks.filter_by(slug=slug).first():
        raise APIError("You already have a notebook at that address", 409)
    if user.notebooks.count() >= 50:
        raise APIError("You can publish at most 50 notebooks", 400)
    nb = Notebook(user_id=user.id, label=label, slug=slug,
                  title=(str(data.get("title") or "").strip()[:255] or label.split("/")[-1]),
                  description=str(data.get("description") or "")[:2000])
    db.session.add(nb)
    db.session.commit()
    return jsonify(_nb_dict(nb)), 201


def _own_notebook(user, nb_id):
    nb = db.session.get(Notebook, nb_id)
    if nb is None or nb.user_id != user.id:
        raise APIError("Notebook not found", 404)
    return nb


@bp.patch("/notebooks/<int:nb_id>")
@bp.put("/notebooks/<int:nb_id>")
@login_required
def update_notebook(user, nb_id):
    nb = _own_notebook(user, nb_id)
    data = request.get_json(silent=True) or {}
    if "slug" in data:
        slug = _clean_slug(data["slug"])
        if slug != nb.slug and user.notebooks.filter_by(slug=slug).first():
            raise APIError("You already have a notebook at that address", 409)
        nb.slug = slug
    if "title" in data:
        nb.title = str(data["title"] or "").strip()[:255] or nb.label
    if "description" in data:
        nb.description = str(data["description"] or "")[:2000]
    nb.updated_at = utcnow()
    db.session.commit()
    return jsonify(_nb_dict(nb))


@bp.delete("/notebooks/<int:nb_id>")
@login_required
def unpublish_notebook(user, nb_id):
    nb = _own_notebook(user, nb_id)
    db.session.delete(nb)
    db.session.commit()
    return jsonify({"ok": True})


# ---- public notebooks (no auth) --------------------------------------------

_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def _public_rate_limit():
    limit = current_app.config.get("PUBLIC_MAX_PER_MINUTE", 120)
    now = time.time()
    ip = client_ip()
    with _hits_lock:
        q = _hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            err = APIError("Too many requests, please slow down.", 429)
            err.retry_after = max(1, int(60 - (now - q[0])))
            raise err
        q.append(now)
        if len(_hits) > 10000:  # drop idle visitors so memory stays bounded
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
                del _hits[k]


def _public_user(username):
    _public_rate_limit()
    u = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if u is None or not u.is_active:
        raise APIError("Not found", 404)
    return u


def _public_nb(u, slug):
    nb = u.notebooks.filter_by(slug=slug.lower()).first()
    if nb is None:
        raise APIError("Not found", 404)
    return nb


def _public_user_dict(u):
    return {"username": u.username, "display_name": u.display_name or u.username}


def _excerpt(content, n=240):
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", content or "")          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)                # links -> text
    text = re.sub(r"\[\[([^\]|]*)(?:\|([^\]]*))?\]\]", lambda m: m.group(2) or m.group(1), text)
    text = re.sub(r"[#>*_`~|-]+", " ", text)
    text = " ".join(text.split())
    return text[:n] + ("…" if len(text) > n else "")


def _public_response(payload):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=60"
    resp.headers["X-Robots-Tag"] = "noindex" if current_app.config.get("PUBLIC_NOINDEX", False) else "all"
    return resp


@bp.get("/public/u/<username>")
def public_profile(username):
    u = _public_user(username)
    nbs = u.notebooks.order_by(Notebook.published_at.desc()).all()
    return _public_response({"user": _public_user_dict(u), "notebooks": [
        {k: v for k, v in _nb_dict(nb).items() if k != "id"} for nb in nbs]})


@bp.get("/public/u/<username>/<slug>")
def public_notebook(username, slug):
    u = _public_user(username)
    nb = _public_nb(u, slug)
    notes = _notebook_notes(nb)
    return _public_response({
        "user": _public_user_dict(u),
        "notebook": {k: v for k, v in _nb_dict(nb, count=len(notes)).items() if k != "id"},
        "notes": [{"id": n.id, "title": n.title, "excerpt": _excerpt(n.content), "tags": n.tags,
                   "updated_at": iso(n.updated_at)} for n in notes],
    })


@bp.get("/public/u/<username>/<slug>/notes/<note_id>")
def public_note(username, slug, note_id):
    u = _public_user(username)
    nb = _public_nb(u, slug)
    note = next((n for n in _notebook_notes(nb) if n.id == note_id.lower()), None)
    if note is None:
        raise APIError("Not found", 404)
    return _public_response({
        "user": _public_user_dict(u),
        "notebook": {k: v for k, v in _nb_dict(nb).items() if k != "id"},
        "note": {"id": note.id, "title": note.title, "content": note.content, "tags": note.tags,
                 "updated_at": iso(note.updated_at)},
    })


# ---- comments --------------------------------------------------------------

MAX_COMMENT = 5000


def _comment_note(user, note_id, need="view"):
    note = _get_note(user, note_id, need)
    if note.encrypted:
        raise APIError("Encrypted notes cannot have comments", 409)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    return note


def _get_comment(note, cid):
    c = db.session.get(NoteComment, cid)
    if c is None or c.note_id != note.id or c.deleted_at is not None:
        raise APIError("Comment not found", 404)
    return c


@bp.get("/notes/<note_id>/comments")
@login_required
def list_comments(user, note_id):
    note = _comment_note(user, note_id)
    now = utcnow()
    q = note.comments
    since = parse_dt(request.args.get("since"), "since")
    if since:
        q = q.filter(NoteComment.updated_at > since)  # includes tombstones (deleted: true)
    else:
        q = q.filter(NoteComment.deleted_at.is_(None))
    perm = note.permission_for(user)
    return jsonify({"comments": [c.to_dict(user, perm) for c in q.order_by(NoteComment.created_at).all()],
                    "server_time": iso(now)})


@bp.post("/notes/<note_id>/comments")
@login_required
def add_comment(user, note_id):
    note = _comment_note(user, note_id)
    data = request.get_json(silent=True) or {}
    body = str(data.get("body") or "").strip()
    if not body:
        raise APIError("Comment cannot be empty")
    if len(body) > MAX_COMMENT:
        raise APIError(f"Comments are limited to {MAX_COMMENT} characters")
    anchor = data.get("anchor")
    if anchor is not None and not isinstance(anchor, str):
        raise APIError("anchor must be a string")
    if note.comments.filter(NoteComment.deleted_at.is_(None)).count() >= 1000:
        raise APIError("This note has too many comments", 400)
    now = utcnow()
    c = NoteComment(note_id=note.id, user_id=user.id, body=body, anchor=(anchor or None) and anchor[:500],
                    created_at=now, updated_at=now)
    db.session.add(c)
    _touch(note, now)  # so other devices see the new comment_count on their next sync
    db.session.commit()
    return jsonify(c.to_dict(user, note.permission_for(user))), 201


@bp.patch("/notes/<note_id>/comments/<int:cid>")
@bp.put("/notes/<note_id>/comments/<int:cid>")
@login_required
def edit_comment(user, note_id, cid):
    note = _comment_note(user, note_id)
    c = _get_comment(note, cid)
    perm = note.permission_for(user)
    data = request.get_json(silent=True) or {}
    if "body" in data:
        if c.user_id != user.id:
            raise APIError("Only the author can edit this comment", 403)
        body = str(data.get("body") or "").strip()
        if not body or len(body) > MAX_COMMENT:
            raise APIError(f"Comment must be 1-{MAX_COMMENT} characters")
        c.body = body
    if "resolved" in data:
        if perm not in ("owner", "edit"):
            raise APIError("Only the owner or editors can resolve comments", 403)
        c.resolved = bool(data["resolved"])
    c.updated_at = utcnow()
    db.session.commit()
    return jsonify(c.to_dict(user, perm))


@bp.delete("/notes/<note_id>/comments/<int:cid>")
@login_required
def delete_comment(user, note_id, cid):
    note = _comment_note(user, note_id)
    c = _get_comment(note, cid)
    if c.user_id != user.id and note.user_id != user.id:
        raise APIError("Only the author or the note owner can delete this comment", 403)
    now = utcnow()
    c.deleted_at = now
    c.updated_at = now
    c.body = ""
    c.anchor = None
    _touch(note, now)
    db.session.commit()
    return jsonify({"ok": True})
