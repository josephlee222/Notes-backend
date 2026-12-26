"""What names a label besides notes: public notebooks, and AI connections limited to labels. When a label is renamed,
merged or deleted they can go along, and go back when that is undone."""
from flask import Blueprint, jsonify, request

from .extensions import db, write_lock
from .labels import renamed, under
from .models import McpGrant, iso, utcnow
from .notes import clean_tags
from .social import _clean_slug, _notebook_url, add_notebook
from .utils import APIError, login_required, parse_dt, text_field

bp = Blueprint("label_uses", __name__, url_prefix="/api")


def _limited_apps(user):
    return [g for g in user.mcp_grants.filter(McpGrant.revoked_at.is_(None)) if g.label_limit]


def uses(user):
    return {
        "notebooks": [{"id": nb.id, "label": nb.label, "title": nb.title, "slug": nb.slug, "url": _notebook_url(user, nb)}
                      for nb in user.notebooks],
        "apps": [{"id": g.id, "name": g.name, "labels": g.label_limit} for g in _limited_apps(user)],
    }


def move(user, old, new, notebooks=False, apps=False, recursive=False):
    """The label old is called new now, or was deleted (new=None). Caller commits.

    notebooks: the public notebooks of old and of labels nested under it are of the new label from now on, at the same
    address. With new=None the notebook of old is unpublished (recursive: the ones of labels nested under it too).
    apps: AI connections limited to old, or to a label nested under it, are limited to the new label. With new=None they
    stay as they are: a connection without a label left in its limit would see every note.

    Returns {"notebooks": how many changed, "apps": how many changed, "undo": what undo() needs, or None}."""
    before = {"notebooks": [], "apps": []}
    for nb in user.notebooks if notebooks else ():
        if new is not None:
            label = renamed(nb.label, old, new)
            if label != nb.label:
                before["notebooks"].append({"id": nb.id, "label": nb.label})
                nb.label = label
        elif under(nb.label, old) if recursive else nb.label.lower() == old.lower():
            before["notebooks"].append({"label": nb.label, "slug": nb.slug, "title": nb.title,
                                        "description": nb.description, "published_at": iso(nb.published_at)})
            db.session.delete(nb)
    for grant in _limited_apps(user) if apps and new is not None else ():
        limit = clean_tags([renamed(label, old, new) for label in grant.label_limit])
        if limit != grant.label_limit:
            before["apps"].append({"id": grant.id, "labels": grant.label_limit})
            grant.label_limit = limit
    counts = {what: len(changed) for what, changed in before.items()}
    return {**counts, "undo": before if any(counts.values()) else None}


def _items(data, key):
    items = data.get(key, []) if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise APIError("undo must be what an earlier answer held")
    return items


def undo(user, data):
    """Put back what a move() changed. Caller commits. It comes back from the browser, so it is read like anything a
    person sends: only their own notebooks and connections, and labels that could have been typed. What is gone by now is
    left out, and a limit is never emptied."""
    done = {"notebooks": 0, "apps": 0}
    published = list(user.notebooks)
    for item in _items(data, "notebooks"):
        label = clean_tags([item.get("label")])
        if not label:
            raise APIError("label is required")
        if "id" in item:
            nb = next((nb for nb in published if nb.id == item["id"]), None)
            if nb is not None:
                nb.label = label[0]
        else:
            at = min(parse_dt(item.get("published_at"), "published_at") or utcnow(), utcnow())
            if any(nb.label == label[0] and nb.published_at == at for nb in published):
                continue  # the same request again: its answer got lost
            nb = add_notebook(user, label[0], _clean_slug(item.get("slug")), text_field(item, "title"),
                              text_field(item, "description"), at)
        done["notebooks"] += nb is not None
    grants = _limited_apps(user)
    for item in _items(data, "apps"):
        limit = clean_tags(item.get("labels"))[:20]
        grant = next((g for g in grants if g.id == item.get("id")), None)
        if grant is not None and limit:
            grant.label_limit = limit
            done["apps"] += 1
    return {**done, "undo": None}


@bp.get("/labels/uses")
@login_required
def list_uses(user):
    return jsonify(uses(user))


@bp.post("/labels/moved")
@login_required
def label_moved(user):
    """The web app changes a label note by note (offline too) and then says here what became of it."""
    data = request.get_json(silent=True) or {}
    write_lock()
    if "undo" in data:
        done = undo(user, data["undo"])
    else:
        old, new = text_field(data, "from"), text_field(data, "to")
        # Said in so many words: a "to" that got lost must not unpublish anything.
        if not old or "to" not in data or (data["to"] is not None and not new):
            raise APIError("Send \"from\" and \"to\" (null when the label was deleted)")
        done = move(user, old, clean_tags([new])[0] if new else None, bool(data.get("notebooks")),
                    bool(data.get("apps")), bool(data.get("recursive")))
    db.session.commit()
    return jsonify(done)
