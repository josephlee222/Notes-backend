from flask import Blueprint, jsonify, request

from .extensions import db
from .models import TEMPLATE_CATEGORIES, Note, TemplateListing, TemplateReport, utcnow
from .notes import COLORS_MAX, _get_note, clean_tags
from .modules import requires_module
from .search_index import as_stored, contains, text_contains
from .utils import APIError, admin_required, login_required

bp = Blueprint("marketplace", __name__, url_prefix="/api")


def _category(value):
    value = str(value or "other").strip().lower()
    if value not in TEMPLATE_CATEGORIES:
        raise APIError("category must be one of: " + ", ".join(TEMPLATE_CATEGORIES))
    return value


def _color(value):
    if value is not None and not isinstance(value, str):
        raise APIError("color must be a string or null")
    return (value or "").strip()[:COLORS_MAX] or None


def count_install(item):
    # Added up by the database: two installs at the same moment would otherwise count as one.
    TemplateListing.query.filter_by(id=item.id).update({"installs": TemplateListing.installs + 1})


def get_listing_for(user, listing_id):
    return _get_listing(listing_id, user)


def _get_listing(listing_id, user=None, allow_hidden=False):
    item = db.session.get(TemplateListing, listing_id)
    if item is None or (item.hidden and not allow_hidden and not (user and (user.id == item.author_id or user.is_admin))):
        raise APIError("Template not found", 404)
    return item


def _page_args():
    try:
        page = min(100_000, max(1, int(request.args.get("page", 1))))
        per_page = min(100, max(1, int(request.args.get("per_page", 30))))
    except ValueError:
        raise APIError("page and per_page must be integers")
    return page, per_page


def _search(q, include_hidden=False):
    query = TemplateListing.query
    if not include_hidden:
        query = query.filter(TemplateListing.hidden.is_(False))
    if q:
        for term in q.replace("\0", " ").split()[:10]:
            query = query.filter(db.or_(
                contains(TemplateListing.title, term), contains(TemplateListing.description, term),
                contains(TemplateListing.tags_json, as_stored(term)), text_contains(TemplateListing.content, term)))
    return query


@bp.get("/marketplace")
@login_required
@requires_module("marketplace")
def browse(user):
    page, per_page = _page_args()
    query = _search(request.args.get("q"))
    if request.args.get("category"):
        query = query.filter(TemplateListing.category == request.args["category"].lower())
    if request.args.get("sort", "popular") == "new":
        query = query.order_by(TemplateListing.created_at.desc(), TemplateListing.id)
    else:
        # (The id settles what is left, so that no template is on two pages, or on none.)
        query = query.order_by(TemplateListing.installs.desc(), TemplateListing.created_at.desc(), TemplateListing.id)
    total = query.count()
    items = query.offset((page - 1) * per_page).limit(per_page).all()
    counts = dict(db.session.query(TemplateListing.category, db.func.count()).filter(
        TemplateListing.hidden.is_(False)).group_by(TemplateListing.category).all())
    listings = [i.to_dict() for i in items]
    return jsonify({
        "templates": listings, "listings": listings, "total": total, "page": page, "per_page": per_page,
        "categories": [{"name": c, "count": counts.get(c, 0)} for c in TEMPLATE_CATEGORIES],
    })


@bp.get("/marketplace/mine")
@login_required
@requires_module("marketplace")
def mine(user):
    items = user.templates.order_by(TemplateListing.created_at.desc()).all()
    listings = [i.to_dict() for i in items]
    return jsonify({"templates": listings, "listings": listings})


@bp.get("/marketplace/<listing_id>")
@login_required
@requires_module("marketplace")
def get_listing(user, listing_id):
    return jsonify(_get_listing(listing_id, user).to_dict())


@bp.post("/marketplace")
@login_required
@requires_module("marketplace")
def publish(user):
    return jsonify(publish_listing(user, request.get_json(silent=True) or {}).to_dict()), 201


def new_listing(user, data):
    """The template publish_listing would save, with every check made (AI apps show a preview first)."""
    note = None
    if data.get("note_id"):
        note = _get_note(user, data["note_id"], "owner")
        if note.encrypted:
            raise APIError("Encrypted notes cannot be published", 409)
    title = str(data.get("title") or (note.title if note else "") or "").strip()[:255]
    content = data.get("content") if "content" in data else (note.content if note else "")
    if not title:
        raise APIError("title is required")
    if not isinstance(content, str) or not content.strip():
        raise APIError("content is required")
    if len(content) > 200_000:
        raise APIError("Template content is too large", 413)
    if user.templates.filter(TemplateListing.created_at > utcnow().replace(hour=0, minute=0, second=0)).count() >= 50:
        raise APIError("Daily publishing limit reached", 429)
    item = TemplateListing(
        author_id=user.id, source_note_id=note.id if note else None, title=title,
        description=str(data.get("description") or "")[:2000], content=content,
        color=_color(data["color"]) if "color" in data else (note.color if note else None),
        category=_category(data.get("category")),
    )
    item.tags = clean_tags(data.get("tags"))  # never the note's own: how people organise their notes is private
    return item


def publish_listing(user, data):
    item = new_listing(user, data)
    db.session.add(item)
    db.session.commit()
    return item


@bp.put("/marketplace/<listing_id>")
@bp.patch("/marketplace/<listing_id>")
@login_required
@requires_module("marketplace")
def update_listing(user, listing_id):
    item = _get_listing(listing_id, user)
    if item.author_id != user.id:
        raise APIError("Only the author can edit this template", 403)
    data = request.get_json(silent=True) or {}
    if data.get("resync") and item.source_note_id:
        note = db.session.get(Note, item.source_note_id)
        if note and note.user_id == user.id and not note.encrypted and not note.purged:
            item.title, item.content, item.color = note.title or item.title, note.content, note.color
    if "title" in data:
        title = str(data["title"] or "").strip()[:255]
        if not title:
            raise APIError("title is required")
        item.title = title
    if "description" in data:
        item.description = str(data["description"] or "")[:2000]
    if "content" in data:
        if not isinstance(data["content"], str) or not data["content"].strip():
            raise APIError("content is required")
        item.content = data["content"]
    if "tags" in data:
        item.tags = clean_tags(data["tags"])
    if "color" in data:
        item.color = _color(data["color"])
    if "category" in data:
        item.category = _category(data["category"])
    item.updated_at = utcnow()
    db.session.commit()
    return jsonify(item.to_dict())


@bp.delete("/marketplace/<listing_id>")
@login_required
@requires_module("marketplace")
def unpublish(user, listing_id):
    item = _get_listing(listing_id, user)
    if item.author_id != user.id and not user.is_admin:
        raise APIError("Only the author or an admin can remove this template", 403)
    db.session.delete(item)
    db.session.commit()
    return jsonify({"ok": True})


@bp.post("/marketplace/<listing_id>/install")
@login_required
@requires_module("marketplace")
def install(user, listing_id):
    item = _get_listing(listing_id, user)
    count_install(item)
    db.session.commit()
    return jsonify(item.to_dict())


@bp.post("/marketplace/<listing_id>/report")
@login_required
@requires_module("marketplace")
def report(user, listing_id):
    """Reported until an admin dismisses it. The reason is one of the app's own sentences, what the person wrote about it
    on the lines after that, or both left out."""
    item = _get_listing(listing_id, user)
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason") or "").strip()[:500]
    mine = item.reports.filter_by(user_id=user.id).first()
    if mine is None:
        db.session.add(TemplateReport(listing_id=item.id, user_id=user.id, reason=reason))
    elif reason:
        mine.reason = reason  # said again, with more to it perhaps
    db.session.commit()
    return jsonify({"ok": True}), 201


# ---- admin moderation ------------------------------------------------------

@bp.get("/admin/marketplace")
@admin_required
def admin_list(admin):
    """All templates, or only those that were reported (reported=1) and that are or aren't hidden (hidden=1 or 0)."""
    page, per_page = _page_args()
    query = _search(request.args.get("q"), include_hidden=True)
    if request.args.get("reported", "").lower() in ("1", "true"):
        query = query.filter(TemplateListing.reports.any())
    if request.args.get("hidden") in ("0", "1"):
        query = query.filter(TemplateListing.hidden.is_(request.args["hidden"] == "1"))
    total = query.count()
    items = (query.order_by(TemplateListing.created_at.desc(), TemplateListing.id)
             .offset((page - 1) * per_page).limit(per_page).all())
    listings = [i.to_dict(admin=True) for i in items]
    return jsonify({"templates": listings, "listings": listings, "total": total, "page": page, "per_page": per_page})


@bp.patch("/admin/marketplace/<listing_id>")
@admin_required
def admin_update(admin, listing_id):
    item = _get_listing(listing_id, admin, allow_hidden=True)
    data = request.get_json(silent=True) or {}
    if "hidden" in data:
        item.hidden = bool(data["hidden"])
    if data.get("clear_reports"):
        for r in item.reports:
            db.session.delete(r)
    if "category" in data:
        item.category = _category(data["category"])
    db.session.commit()
    return jsonify(item.to_dict(admin=True))


@bp.delete("/admin/marketplace/<listing_id>")
@admin_required
def admin_delete(admin, listing_id):
    item = _get_listing(listing_id, admin, allow_hidden=True)
    db.session.delete(item)
    db.session.commit()
    return jsonify({"ok": True})
