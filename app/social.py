"""Graph view data, public notebooks and note comments."""
import re
import threading
import time
import unicodedata
from collections import defaultdict, deque

from flask import Blueprint, current_app, jsonify, request

from .extensions import db, write_lock
from .label_prefs import colors_under
from .labels import MAX_LABEL, has_label, labelled, under
from .models import Note, NoteComment, Notebook, iso, prefetch_notes, utcnow
from .notes import WIKI_LINK, _accessible_query, _get_note, _touch, mine_col, with_personal
from .modules import enabled as modules_enabled, requires_module
from .services.plain import plain_snippet, without_addresses, without_front_matter
from .utils import APIError, client_ip, find_user, login_required, parse_dt

bp = Blueprint("social", __name__, url_prefix="/api")


# ---- graph -----------------------------------------------------------------

def build_graph(user, label=None, include_archived=False, keep=None):
    """Notes and [[wiki link]] edges among the notes the user can see, except locked ones, with the user's own labels and
    archive deciding. keep(note) narrows the visible notes."""
    q = with_personal(_accessible_query(user), user).filter(
        Note.deleted_at.is_(None), Note.encrypted.is_(None), Note.locked.is_(False))
    if not include_archived:
        q = q.filter(mine_col(user, "archived").is_(False))
    notes = q.order_by(Note.edited_at.desc()).limit(5000).all()
    prefetch_notes(notes, user)
    if keep is not None:
        notes = [n for n in notes if keep(n)]
    by_id = {n.id: n for n in notes}
    by_title = {}
    for n in notes:  # newest first, so the first one seen wins
        if n.title:
            by_title.setdefault(n.title.strip().lower(), n)
    label = (label or "").strip()
    shown = [n for n in notes if not label or has_label(n.settings_for(user).tags, label)]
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
    return shown, edges, unresolved, out_deg, in_deg


@bp.get("/graph")
@login_required
@requires_module("graph")
def graph(user):
    shown, edges, unresolved, out_deg, in_deg = build_graph(
        user, request.args.get("label"),
        request.args.get("include_archived", "false").lower() in ("1", "true"))
    nodes = [{"id": n.id, "title": n.title, "tags": n.settings_for(user).tags, "color": n.settings_for(user).color,
              "updated_at": iso(n.edited_at or n.updated_at), "links_out": out_deg[n.id], "links_in": in_deg[n.id]} for n in shown]
    return jsonify({"nodes": nodes, "edges": edges, "unresolved": unresolved[:1000]})


# ---- public notebooks (owner side) -----------------------------------------

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")


# Latin letters that are more than a plain one with an accent on it.
_PLAIN = str.maketrans({"ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "ı": "i"})


def slugify(text):
    """The web address for a label: Café is cafe, and one without Latin letters or digits (仕事) is notebook."""
    letters = unicodedata.normalize("NFKD", (text or "").lower().translate(_PLAIN))
    s = re.sub(r"[^a-z0-9]+", "-", "".join(c for c in letters if not unicodedata.combining(c))).strip("-")
    return s[:80].strip("-") or "notebook"


def _notebook_url(user, nb):
    return f"{current_app.config['FRONTEND_URL']}/u/{user.username}/{nb.slug}"


def _in_notebook(nb):
    """Query for the notes a notebook shows: what its owner sees when they open the label."""
    return Note.query.filter(
        Note.user_id == nb.user_id, Note.deleted_at.is_(None), Note.purged.is_(False), Note.encrypted.is_(None),
        Note.locked.is_(False), Note.archived.is_(False), Note.is_template.is_(False), labelled(Note.tags_json, nb.label),
    )


def hidden(note, **then):
    """Whether something keeps a note out of public notebooks whatever its labels are: the rest of _in_notebook. then:
    archived, is_template or deleted, as they are going to be."""
    held = {"archived": note.archived, "is_template": note.is_template, "deleted": note.deleted_at is not None, **then}
    return bool(note.purged or note.encrypted or note.locked or any(held.values()))


def _notebook_notes(nb):
    return _in_notebook(nb).order_by(Note.pinned.desc(), Note.edited_at.desc()).all()


def public_places(user, tags=None):
    """The public notebooks a note of the user's with these labels is in, unless it is hidden(). All of them without tags.
    [{"id", "label", "title", "url"}]"""
    if not modules_enabled(user, "notebooks"):  # then their pages are gone
        return []
    return [{"id": nb.id, "label": nb.label, "title": nb.title, "url": _notebook_url(user, nb)}
            for nb in user.notebooks if tags is None or has_label(tags, nb.label)]


def _nb_dict(nb, count=None):
    return {
        "id": nb.id, "label": nb.label, "slug": nb.slug, "title": nb.title, "description": nb.description,
        "url": _notebook_url(nb.owner, nb),
        "note_count": _in_notebook(nb).count() if count is None else count,
        "published_at": iso(nb.published_at), "updated_at": iso(nb.updated_at),
    }


def _clean_slug(value):
    slug = str(value or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise APIError("slug may only use a-z, 0-9 and '-' (max 80 characters)")
    return slug


@bp.get("/notebooks")
@login_required
@requires_module("notebooks")
def list_notebooks(user):
    return jsonify({"notebooks": [_nb_dict(nb) for nb in user.notebooks.order_by(Notebook.published_at.desc())]})


def _slug_taken():
    err = APIError("You already have a notebook at that address", 409)
    err.code = "slug_taken"
    return err


def _notebook(user, label, slug, title="", description="", published_at=None):
    """An unsaved notebook of label at slug, or at the next free address after it (recipes-2)."""
    taken = {nb.slug for nb in user.notebooks}
    if len(taken) >= 50:
        raise APIError("You can publish at most 50 notebooks", 400)
    free = next(s for s in (slug, *(f"{slug[:70].strip('-')}-{n}" for n in range(2, 60))) if s not in taken)
    return Notebook(user_id=user.id, label=label, slug=free, title=title[:255] or label.split("/")[-1],
                    description=description[:2000], published_at=published_at or utcnow())


def add_notebook(user, label, slug, title="", description="", published_at=None):
    """Publish label at slug, or at the next free address after it. Caller commits."""
    nb = _notebook(user, label, slug, title, description, published_at)
    db.session.add(nb)
    db.session.flush()
    return nb


def new_notebook(user, data):
    """The notebook create_notebook would save, with every check made (AI apps show a preview first)."""
    label = str(data.get("label") or "").strip()[:MAX_LABEL]
    if not label:
        raise APIError("label is required")
    given = _clean_slug(data["slug"]) if data.get("slug") else None
    slug = given or slugify(label)
    # Without an address given the next free one will do: 仕事 and 会議 both start from "notebook". Not for the same label
    # a second time, though.
    if any(nb.slug == given if given else nb.slug.startswith(slug) and nb.label.lower() == label.lower()
           for nb in user.notebooks):
        raise _slug_taken()
    return _notebook(user, label, slug, str(data.get("title") or "").strip(), str(data.get("description") or ""))


def create_notebook(user, data):
    write_lock()
    nb = new_notebook(user, data)
    db.session.add(nb)
    db.session.commit()
    return nb


def own_notebook(user, nb_id):
    nb = db.session.get(Notebook, nb_id)
    if nb is None or nb.user_id != user.id:
        raise APIError("Notebook not found", 404)
    return nb


_own_notebook = own_notebook


def edit_notebook(user, nb, data):
    if "slug" in data and data["slug"] is not None:
        slug = _clean_slug(data["slug"])
        if slug != nb.slug and user.notebooks.filter_by(slug=slug).first():
            raise _slug_taken()
        nb.slug = slug
    if "title" in data and data["title"] is not None:
        nb.title = str(data["title"] or "").strip()[:255] or nb.label
    if "description" in data and data["description"] is not None:
        nb.description = str(data["description"] or "")[:2000]
    nb.updated_at = utcnow()
    db.session.commit()
    return nb


def delete_notebook(user, nb):
    db.session.delete(nb)
    db.session.commit()


@bp.post("/notebooks")
@login_required
@requires_module("notebooks")
def publish_notebook(user):
    return jsonify(_nb_dict(create_notebook(user, request.get_json(silent=True) or {}))), 201


@bp.patch("/notebooks/<int:nb_id>")
@bp.put("/notebooks/<int:nb_id>")
@login_required
@requires_module("notebooks")
def update_notebook(user, nb_id):
    nb = own_notebook(user, nb_id)
    return jsonify(_nb_dict(edit_notebook(user, nb, request.get_json(silent=True) or {})))


@bp.delete("/notebooks/<int:nb_id>")
@login_required
@requires_module("notebooks")
def unpublish_notebook(user, nb_id):
    delete_notebook(user, own_notebook(user, nb_id))
    return jsonify({"ok": True})


# ---- public notebooks (no auth) --------------------------------------------

_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def _public_rate_limit(og=False):
    # Link-preview crawlers arrive via the frontend server, so they share one IP: separate, generous bucket.
    limit = current_app.config.get("OG_MAX_PER_MINUTE" if og else "PUBLIC_MAX_PER_MINUTE", 600 if og else 120)
    now = time.time()
    ip = ("og:" if og else "") + client_ip()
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


def _public_user(username, og=False):
    _public_rate_limit(og)
    u = find_user(username)
    # Public pages follow the owner's modules: with Public notebooks off, their pages are gone (not deleted).
    if u is None or not u.is_active or not modules_enabled(u, "notebooks"):
        raise APIError("Not found", 404)
    return u


def _public_nb(u, slug):
    nb = u.notebooks.filter_by(slug=slug.lower()).first()
    if nb is None:
        raise APIError("Not found", 404)
    return nb


def _public_user_dict(u):
    return {"username": u.username, "display_name": u.display_name or u.username}


def _preview(content, max_chars=600, max_lines=10):
    """The first lines of a note, about 600 characters at most, for the web app to draw as a card. Markdown still, but
    without the addresses of links and pictures, which can be longer than all the text, and cut between two words."""
    out, room = [], max_chars
    for line in without_front_matter(content or "").lstrip("\n").split("\n", max_lines)[:max_lines]:
        line = without_addresses(line)
        out.append(line if len(line) <= room else line[:room].rpartition(" ")[0] or line[:room])
        room -= len(line) + 1
        if room <= 0:
            break
    return "\n".join(out)


def _public_response(payload):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=60"
    resp.headers["X-Robots-Tag"] = "noindex" if current_app.config.get("PUBLIC_NOINDEX", False) else "all"
    return resp


@bp.get("/public/u/<username>")
def public_profile(username):
    u = _public_user(username)
    nbs = u.notebooks.order_by(Notebook.published_at.desc()).all()
    out = []
    for nb in nbs:
        notes = _notebook_notes(nb)
        d = {k: v for k, v in _nb_dict(nb, count=len(notes)).items() if k != "id"}
        d["chapters"] = chapters(nb.label, notes)
        out.append(d)
    return _public_response({"user": _public_user_dict(u), "notebooks": out})


def _natural_key(s):
    # isdecimal: ① and ² count as digits too, but not for int().
    return [(0, int(p), "") if p.isdecimal() else (1, 0, p) for p in re.split(r"(\d+)", s.casefold()) if p]


def chapters(label, notes, limit=8):
    """Distinct top-level sub-label names under `label` in these notes, naturally sorted.
    The casing from the oldest note wins."""
    depth = label.count("/") + 1
    seen = {}
    for n in sorted(notes, key=lambda n: getattr(n, "created_at", None) or 0):
        for t in filter(lambda t: under(t, label), n.tags):
            name = "".join(t.split("/")[depth:depth + 1]).strip()
            if name and name.casefold() not in seen:
                seen[name.casefold()] = name
    return sorted(seen.values(), key=_natural_key)[:limit]


def _public_labels(note, nb):
    """The note's labels that belong to the notebook. Its others are the owner's business."""
    return [t for t in note.tags if under(t, nb.label)]


@bp.get("/public/u/<username>/<slug>")
def public_notebook(username, slug):
    u = _public_user(username)
    nb = _public_nb(u, slug)
    notes = _notebook_notes(nb)
    return _public_response({
        "user": _public_user_dict(u),
        "notebook": {k: v for k, v in _nb_dict(nb, count=len(notes)).items() if k != "id"},
        "notes": [{"id": n.id, "title": n.title, "excerpt": plain_snippet(n.content, 240, " "), "preview": _preview(n.content),
                   "tags": _public_labels(n, nb), "updated_at": iso(n.edited_at or n.updated_at)} for n in notes],
        "label_colors": colors_under(u, nb.label),
    })


@bp.get("/public/u/<username>/<slug>/notes/<note_id>")
def public_note(username, slug, note_id):
    u = _public_user(username)
    nb = _public_nb(u, slug)
    note = _in_notebook(nb).filter(Note.id == note_id.lower()).first()
    if note is None:
        raise APIError("Not found", 404)
    return _public_response({
        "user": _public_user_dict(u),
        "notebook": {k: v for k, v in _nb_dict(nb).items() if k != "id"},
        "note": {"id": note.id, "title": note.title, "content": note.content, "tags": _public_labels(note, nb),
                 "image_sizes": note.image_sizes, "updated_at": iso(note.edited_at or note.updated_at)},
        "label_colors": colors_under(u, nb.label),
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
@requires_module("comments")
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
@requires_module("comments")
def add_comment(user, note_id):
    from .services.notes import add_comment as add

    note = _comment_note(user, note_id)
    data = request.get_json(silent=True) or {}
    c = add(user, note, data.get("body"), data.get("anchor"))
    return jsonify(c.to_dict(user, note.permission_for(user))), 201


@bp.patch("/notes/<note_id>/comments/<int:cid>")
@bp.put("/notes/<note_id>/comments/<int:cid>")
@login_required
@requires_module("comments")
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
@requires_module("comments")
def delete_comment(user, note_id, cid):
    note = _comment_note(user, note_id)
    remove_comment(user, note, cid)
    return jsonify({"ok": True})


def remove_comment(user, note, cid):
    """Delete a comment (kept as a tombstone so other devices drop it on their next sync)."""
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
    return c


# ---- link previews for crawlers (Open Graph) -------------------------------
# A crawler asks for everyone who will see the preview, in no language of its own. So it is made of the owner's words only:
# titles, names and text, nothing like "3 notes by".

from html import escape as _esc  # noqa: E402

IMG_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)")
SITE = "Cloud Notepad"
OG_TITLES = 6  # more than fit in a preview


def _abs_image(content):
    m = IMG_RE.search(content or "")
    if not m:
        return None
    url = m.group(1)
    if url.startswith("https://") or url.startswith("http://"):
        return url
    if url.startswith("/uploads/"):
        base = current_app.config.get("PUBLIC_URL") or request.host_url.rstrip("/")
        return base + url
    return None


def _og_page(title, description="", url="", og_type="website", image=None, status=200):
    desc = " ".join((description or "").split())
    if len(desc) > 160:
        desc = desc[:159].rstrip() + "…"
    t, d, u = _esc(title), _esc(desc), _esc(url)
    meta = [
        f'<meta property="og:title" content="{t}">',
        f'<meta property="og:type" content="{og_type}">',
        f'<meta property="og:url" content="{u}">',
        f'<meta property="og:site_name" content="{SITE}">',
        f'<meta name="twitter:card" content="{"summary_large_image" if image else "summary"}">',
        f'<meta name="twitter:title" content="{t}">',
    ]
    if desc:
        meta += [f'<meta {name} content="{d}">' for name in ('name="description"', 'property="og:description"',
                                                             'name="twitter:description"')]
    if image:
        meta += [f'<meta property="og:image" content="{_esc(image)}">',
                 f'<meta name="twitter:image" content="{_esc(image)}">']
    html = ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
            f"<title>{t}</title>" + "".join(meta) + f'<link rel="canonical" href="{u}">'
            + f'</head><body><h1>{t}</h1><p>{d}</p><p><a href="{u}">{u}</a></p></body></html>')
    resp = current_app.response_class(html, status=status, mimetype="text/html")
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


def _og_not_found():
    return _og_page(SITE, url=current_app.config["FRONTEND_URL"], status=404)


def _og_guard(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except APIError as e:
            if e.status == 404:
                return _og_not_found()
            raise
    return wrapper


def _front(path):
    return current_app.config["FRONTEND_URL"] + path


def _name(u):
    return u.display_name or u.username


@bp.get("/public/og/u/<username>")
@_og_guard
def og_user(username):
    u = _public_user(username, og=True)
    books = u.notebooks.order_by(Notebook.published_at.desc()).limit(OG_TITLES)
    return _og_page(f"{_name(u)} · {SITE}", " · ".join(nb.title for nb in books), _front(f"/u/{u.username}"))


@bp.get("/public/og/u/<username>/<slug>")
@_og_guard
def og_notebook(username, slug):
    u = _public_user(username, og=True)
    nb = _public_nb(u, slug)
    desc = nb.description.strip()
    if not desc:
        notes = _in_notebook(nb).filter(Note.title != "").order_by(Note.edited_at.desc()).limit(OG_TITLES)
        desc = " · ".join(n.title for n in notes)
    return _og_page(f"{nb.title} · {_name(u)}", desc, _front(f"/u/{u.username}/{nb.slug}"))


@bp.get("/public/og/u/<username>/<slug>/<note_id>")
@bp.get("/public/og/u/<username>/<slug>/notes/<note_id>")
@_og_guard
def og_note(username, slug, note_id):
    u = _public_user(username, og=True)
    nb = _public_nb(u, slug)
    note = _in_notebook(nb).filter(Note.id == note_id.lower()).first()
    if note is None:
        raise APIError("Not found", 404)
    return _og_page(note.title or f"{nb.title} · {_name(u)}", plain_snippet(note.content, 200, " "),
                    _front(f"/u/{u.username}/{nb.slug}/{note.id}"), og_type="article",
                    image=_abs_image(note.content))
