import json
import re
import uuid
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request

from .extensions import db, write_lock
from .locked import check_edit, ciphertext, text_hash
from .models import (AccessRevocation, Image, prefetch_notes, Note, NoteCollaborator, NoteLiveDoc, NotePresence, NoteVersion,
                     User, iso, utcnow)
from .note_rows import note_dicts
from .modules import requires_module
from .utils import APIError, login_required, parse_dt

bp = Blueprint("notes", __name__, url_prefix="/api")

MAX_TAGS = 50
MAX_TAG = 255  # a label with everything it is nested under ("work/clients/acme")


def _valid_id(note_id):
    try:
        return str(uuid.UUID(str(note_id)))
    except ValueError:
        raise APIError("Note id must be a UUID")


RANK = {"view": 1, "edit": 2, "owner": 3}
UPLOAD_REF = re.compile(r"/uploads/([0-9a-fA-F-]{36}\.[a-z0-9]{2,5})")
WIKI_LINK = re.compile(r"\[\[([^\[\]\n|]+)(?:\|[^\[\]\n]*)?\]\]")


def refresh_ocr_text(note):
    """Recompute what the note borrows from the images it embeds: note.ocr_text (their OCR text, for
    search) and note.image_sizes_json (their pixel sizes, so apps can lay pictures out before they load).
    One query covers both."""
    names = [] if note.encrypted else list(dict.fromkeys(UPLOAD_REF.findall(note.content or "")))
    imgs = Image.query.filter(Image.filename.in_(names)).all() if names else []
    text = "\n".join(i.ocr_text for i in imgs if i.ocr_status == "done" and i.ocr_text)
    note.ocr_text = text or None
    sizes = {i.filename: [i.width, i.height] for i in imgs if i.width and i.height}
    note.image_sizes_json = json.dumps(sizes, separators=(",", ":")) if sizes else None


COLORS_MAX = 32


def _get_note(user, note_id, need="view"):
    note = db.session.get(Note, _valid_id(note_id))
    perm = note.permission_for(user) if note is not None else None
    if perm is None:
        raise APIError("Note not found", 404)
    if RANK[perm] < RANK[need]:
        raise APIError("Only the owner can do that" if need == "owner" else "You only have view access", 403)
    return note


def _get_owned(user, note_id):
    return _get_note(user, note_id, "owner")


_Mine = db.aliased(NoteCollaborator, name="mine")


def with_personal(q, user):
    """Outer-join the user's own NoteCollaborator row, so mine_col() can read their personal settings."""
    return q.outerjoin(_Mine, db.and_(_Mine.note_id == Note.id, _Mine.user_id == user.id))


def mine_col(user, name):
    """SQL for the user's own value of a PERSONAL_FIELDS column (needs with_personal on the query)."""
    return db.case((Note.user_id == user.id, getattr(Note, name)), else_=getattr(_Mine, name))


def _accessible_query(user):
    shared_ids = db.session.query(NoteCollaborator.note_id).filter(NoteCollaborator.user_id == user.id)
    return Note.query.filter(db.or_(Note.user_id == user.id, Note.id.in_(shared_ids)))


def revoke_all_collaborators(note, now):
    for c in note.collaborators.all():
        db.session.add(AccessRevocation(note_id=note.id, user_id=c.user_id, created_at=now))
        db.session.delete(c)


def clean_tags(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise APIError("tags must be an array of strings")
    out = {}
    for t in value:
        if not isinstance(t, str):
            raise APIError("tags must be an array of strings")
        t = t.strip()[:MAX_TAG]
        if t and len(out) < MAX_TAGS:
            out.setdefault(t.lower(), t)
    return list(out.values())


def fold_folder(tags, folder):
    """Folders were merged into labels: add the folder name as a tag (case-insensitive dedupe)."""
    folder = clean_folder(folder)
    return clean_tags(list(tags) + [folder]) if folder else clean_tags(list(tags))


def clean_folder(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise APIError("folder must be a string or null")
    return value.strip()[:120] or None


def _touch(note, now):
    note.synced_at = now


def _far_shorter(before, after):
    """Whether a text of before characters lost a lot (or everything) when it became one of after characters."""
    gone = before - after
    return before > 0 and (after == 0 or (gone > 200 and gone > 0.3 * before))


def loses_text(old, new):
    """Whether going from old to new takes a lot away: History keeps what was there."""
    return _far_shorter(len(old) if old.strip() else 0, len(new) if new.strip() else 0)


def _thin_versions(note, limit):
    """Bring the note back to limit versions. Dropping the oldest would let one busy evening push out last
    week's text, so the one that goes is the one whose neighbours are closest together for its age: versions
    stay close together near now and get further apart the older they are. One with a lot of text that was deleted
    right after it is the last to have it, and counts for five. The newest and oldest stay."""
    size = db.func.length(NoteVersion.content).label("size")
    rows = db.session.query(NoteVersion.id, NoteVersion.created_at, size).filter(
        NoteVersion.note_id == note.id).order_by(NoteVersion.created_at.desc(), NoteVersion.id.desc()).all()
    drop = []

    def room(i):
        newer, it, older = rows[i - 1:i + 2]
        room = (newer.created_at - older.created_at) / (rows[0].created_at - it.created_at + timedelta(minutes=10))
        return room * 5 if _far_shorter(it.size, newer.size) else room

    while len(rows) > max(limit, 2):
        drop.append(rows.pop(min(range(1, len(rows) - 1), key=room)).id)
    if drop:
        NoteVersion.query.filter(NoteVersion.id.in_(drop)).delete()


def snapshot(note, now, force=False, source=None, new_content=None):
    """Save the note's current title/content as a version before it changes. Edits soon after the last version
    share it, unless new_content (the text it changes to) takes a lot away.

    source: name of the AI app about to edit the note (MCP), shown in History.
    A locked note's version is its ciphertext (and new_content the new one).
    """
    held = ("", "", note.encrypted) if note.encrypted else (note.title, note.content, None)
    if not any(held):
        return
    latest = note.versions.first()
    if latest and (latest.title, latest.content, latest.encrypted) == held:
        if source and not latest.source:
            latest.source = source
        return
    interval = timedelta(seconds=current_app.config["VERSION_INTERVAL_SECONDS"])
    if (not force and latest and now - latest.created_at < interval
            and not (new_content is not None and loses_text(held[2] or note.content, new_content))):
        return
    _add_version(note, now, *held, source=source)


def _add_version(note, now, title, content, encrypted, source=None):
    db.session.add(NoteVersion(note_id=note.id, title=title, content=content, encrypted=encrypted, created_at=now,
                               source=source))
    db.session.flush()
    _thin_versions(note, current_app.config["MAX_VERSIONS_PER_NOTE"])


def _forget_text(note):
    """Drop every other copy of the note's text: its versions and the live session's document."""
    from . import live

    for v in note.versions:
        db.session.delete(v)
    note.saves_json = None
    live.forget(note.id)


def purge(note, now):
    note.title = ""
    note.content = ""
    note.tags = []
    note.folder = None
    note.reminder_at = None
    note.share_id = None
    note.pinned = False
    note.purged = True
    note.deleted_at = note.deleted_at or now
    note.archived = False
    note.color = None
    note.is_template = False
    note.locked = False
    note.encrypted = None
    _forget_text(note)
    revoke_all_collaborators(note, now)
    note.updated_at = now
    _touch(note, now)


LIST_START = re.compile(r"\s*([-*+]\s*(\[[ xX]?\])?)?\s*")


def is_blank(note):
    """Nothing in the note but the start of a list, as a new checklist has (src/pages/note/blank.js in the web app)."""
    return not (note.title or note.encrypted) and all(LIST_START.fullmatch(line) for line in note.content.split("\n"))


def delete_for_good(note, now):
    """Erase a note, unless that would take something away that nobody chose to delete: a note that isn't in
    Trash and holds text, has history or is shared goes to Trash instead. (Older versions of the web app erase a
    note when it is left empty.) ?trashed=1 says the person deleted it from Trash themselves, which the server
    may not have heard yet."""
    if (not note.purged and note.deleted_at is None and request.args.get("trashed", "").lower() not in ("1", "true")
            and not (is_blank(note) and not note.versions.first() and not note.collaborators.first())):
        note.deleted_at = note.updated_at = now
        _touch(note, now)
    else:
        purge(note, now)


SAVES_KEPT = 20


def _merge_base(note, data, new_title, new_content, is_new):
    """A client that says which text its edit started from (base_title / base_content) gets a three-way
    merge instead of last-write-wins, so edits made offline don't wipe what others wrote meanwhile.

    sent_hashes: hashes of the texts it sent since that base without getting an answer (the connection dropped).
    When the note holds one of those, the new text was typed on from it: it isn't someone else's edit. A save that comes
    a second time, because its answer got lost, is in the note already (note.saves_json)."""
    from .merge import merge3
    base_c, base_t = data.get("base_content"), data.get("base_title")
    if "content" in data and isinstance(base_c, str):
        saves = json.loads(note.saves_json or "[]")
        at = data.get("updated_at")
        this = at and text_hash(f"{at}\0{base_c}\0{new_content}")[:16]
        if this in saves:
            new_content = note.content
        elif not is_new and note.content != base_c:
            sent = data.get("sent_hashes")
            if not (isinstance(sent, list) and sent and text_hash(note.content) in sent):
                new_content = merge3(base_c, note.content, new_content)
        if this:
            note.saves_json = json.dumps([x for x in saves if x != this][1 - SAVES_KEPT:] + [this])
    if is_new:
        return new_title, new_content
    if "title" in data and isinstance(base_t, str) and note.title != base_t and new_title == base_t[:255]:
        new_title = note.title  # only the other side changed the title
    return new_title, new_content


# How a note is organised is split in two. PERSONAL_FIELDS (pin, archive, colour, labels, reminder) belong to
# each person: the owner's are on the note, a collaborator's on their NoteCollaborator row, so organising a
# shared note never changes it for anyone else. OWNER_FIELDS (template, lock, encryption, old folders) are the
# owner's alone: sync clients send every field, so collaborators' values are ignored there, and direct edits
# (MCP, services.notes.edit) are refused.
PERSONAL_FIELDS = ("pinned", "archived", "color", "tags", "reminder_at")
OWNER_FIELDS = ("folder", "is_template", "locked", "encrypted")
# A new note whose reminder is from before its last edit comes from an import: the reminder stays on it but has had its
# turn. One made offline still rings when it arrives late, since its reminder was ahead when it was written.
PAST_REMINDER = timedelta(minutes=5)
# What an edit of a locked note says about its text.
LOCKED_TEXT = ("title", "content", "locked", "encrypted", "base_title", "base_content", "base_encrypted", "sent_hashes")


def apply_personal(target, data, now):
    """Write the PERSONAL_FIELDS present in data to target (a Note or a NoteCollaborator). True if any changed."""
    before = (target.pinned, target.archived, target.color, target.tags_json, target.reminder_at)
    if "pinned" in data:
        target.pinned = bool(data.get("pinned"))
    if "archived" in data:
        target.archived = bool(data.get("archived"))
    if "color" in data:
        c = data.get("color")
        if c is not None and not isinstance(c, str):
            raise APIError("color must be a string or null")
        target.color = (c or "").strip()[:COLORS_MAX] or None
    if "tags" in data:
        target.tags = clean_tags(data.get("tags"))
    if "reminder_at" in data and data["reminder_at"] != iso(target.reminder_at):
        new_rem = parse_dt(data.get("reminder_at"), "reminder_at")
        if new_rem != target.reminder_at:
            target.reminder_at = new_rem
            target.reminder_sent_at = None
    changed = before != (target.pinned, target.archived, target.color, target.tags_json, target.reminder_at)
    if changed and isinstance(target, NoteCollaborator):
        target.settings_at = now
    return changed


def owner_fields_changed(note, data):
    """The owner-only fields in data whose value differs from the note's."""
    out = []
    for k in OWNER_FIELDS:
        if k not in data:
            continue
        cur = getattr(note, k, None)
        new = data[k]
        if k in ("is_template", "locked"):
            same = bool(new) == bool(cur)
        else:
            same = (new or None) == (cur or None)
        if not same:
            out.append(k)
    return out


def _apply(note, data, now, is_new=False, owner=True, mine=None):
    """Apply a client's note fields. owner: the writer owns the note. mine: a collaborator writer's
    NoteCollaborator row, which receives their PERSONAL_FIELDS (dropped when it's None)."""
    if note.purged:
        return
    if not owner:
        if mine is not None:
            apply_personal(mine, data, now)
        data = {k: v for k, v in data.items() if k not in OWNER_FIELDS and k not in PERSONAL_FIELDS}
    if not owner and "deleted" in data and bool(data.get("deleted")) != (note.deleted_at is not None):
        raise APIError("Only the owner can delete or restore this note", 403)
    if not owner and not (("title" in data and str(data.get("title") or "")[:255] != note.title)
                          or ("content" in data and str(data.get("content") or "") != note.content)):
        return  # nothing of the shared note itself changed: leave its times alone for everyone else
    for flag in ("is_template", "locked"):
        if flag in data:
            setattr(note, flag, bool(data.get(flag)))
    if "encrypted" in data:
        enc = ciphertext(data.get("encrypted"))
        if enc and not note.encrypted:
            if not owner:
                raise APIError("Only the owner can encrypt this note", 403)
            note.share_id = None
            if not is_new:
                _forget_text(note)
                revoke_all_collaborators(note, now)
        elif enc != note.encrypted:
            named = isinstance(data.get("base_encrypted"), str)
            if enc or not named:
                snapshot(note, now, new_content=enc or "", force=not named)
            else:
                for v in note.versions:  # unlocked: once the PIN is removed, nothing would open these any more
                    db.session.delete(v)
        was_locked, note.encrypted = bool(note.encrypted), enc
    else:
        was_locked = bool(note.encrypted)
    new_title = str(data.get("title") or "")[:255] if "title" in data else note.title
    new_content = str(data.get("content") or "") if "content" in data else note.content
    if note.encrypted:
        # Never readable text next to the encrypted one, whatever the app sends. (If there is some from before,
        # it stays: it may be words that are nowhere else.)
        note.locked = True
        new_title, new_content = (note.title, note.content) if was_locked else ("", "")
    else:
        new_title, new_content = _merge_base(note, data, new_title, new_content, is_new)
    content_changed = new_content != note.content
    if not is_new and not was_locked and not note.encrypted and (new_title != note.title or content_changed):
        snapshot(note, now, new_content=new_content)
    note.title = new_title
    note.content = new_content
    if content_changed or is_new or "encrypted" in data:
        refresh_ocr_text(note)
    if owner:
        apply_personal(note, data, now)
    if "folder" in data or note.folder:
        # Folders are now labels. Old clients may still send one: keep it as a tag.
        incoming = clean_folder(data.get("folder")) if "folder" in data else None
        tags = note.tags
        for f in (note.folder, incoming):
            tags = fold_folder(tags, f)
        note.tags = tags
        note.folder = None
    if "deleted" in data:
        if data.get("deleted"):
            note.deleted_at = note.deleted_at or parse_dt(data.get("deleted_at"), "deleted_at") or now
        else:
            note.deleted_at = None
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    note.updated_at = min(client_updated, now) if client_updated else now
    _touch(note, now)


# ---- notes -----------------------------------------------------------------

@bp.get("/notes")
@login_required
def list_notes(user):
    now = utcnow()
    since = parse_dt(request.args.get("since"), "since")
    q = _accessible_query(user)
    revoked = []
    if since:
        since -= timedelta(seconds=current_app.config["SYNC_OVERLAP"])
        mine_changed = db.session.query(NoteCollaborator.note_id).filter(
            NoteCollaborator.user_id == user.id, NoteCollaborator.settings_at > since)
        q = q.filter(db.or_(Note.synced_at > since, Note.id.in_(mine_changed)))
        revoked = [r.note_id for r in AccessRevocation.query.filter(
            AccessRevocation.user_id == user.id, AccessRevocation.created_at > since).all()]
    else:
        include_deleted = request.args.get("include_deleted", "false").lower() in ("1", "true")
        if not include_deleted:
            q = q.filter(Note.deleted_at.is_(None))
    from .services.notes import filter_notes

    flags = {f: request.args[f].lower() in ("1", "true") for f in ("archived", "is_template") if f in request.args}
    q = filter_notes(q, label=request.args.get("tag") or None, folder=request.args.get("folder") or None,
                     text=request.args.get("q") or None, viewer=user, **flags)
    out = note_dicts(q.order_by(Note.pinned.desc(), Note.updated_at.desc()), user)
    seen = {n["id"] for n in out}
    for nid in dict.fromkeys(revoked):
        if nid in seen:
            continue
        n = db.session.get(Note, nid)
        if n is None or n.permission_for(user) is None:
            out.append({"id": nid, "deleted": True, "purged": True, "revoked": True, "title": "",
                        "content": "", "tags": [], "permission": None})
    return jsonify({"notes": out, "server_time": iso(now)})


def _json_str(s):
    import json
    return json.dumps(s).replace("%", r"\%")


@bp.post("/notes")
@login_required
def create_note(user):
    data = request.get_json(silent=True) or {}
    note_id = _valid_id(data["id"]) if data.get("id") else str(uuid.uuid4())
    write_lock()
    existing = db.session.get(Note, note_id)
    if existing is not None:
        perm = existing.permission_for(user)
        if perm is None:
            raise APIError("Note id already in use", 409)
        if perm == "view":
            raise APIError("You only have view access", 403)
        return _upsert(user, existing, data)
    return _upsert(user, None, data, note_id=note_id)


@bp.get("/notes/<note_id>")
@login_required
def get_note(user, note_id):
    return jsonify(_get_note(user, note_id).to_dict())


@bp.put("/notes/<note_id>")
@login_required
def put_note(user, note_id):
    note_id = _valid_id(note_id)
    data = request.get_json(silent=True) or {}
    write_lock()
    note = db.session.get(Note, note_id)
    if note is not None:
        note = _get_note(user, note_id, "edit")
    return _upsert(user, note, data, note_id=note_id)


@bp.patch("/notes/<note_id>")
@login_required
def patch_note(user, note_id):
    data = request.get_json(silent=True) or {}
    write_lock()
    return _upsert(user, _get_note(user, note_id, "edit"), data)


@bp.patch("/notes/<note_id>/mine")
@login_required
def patch_mine(user, note_id):
    """Change only your own pin, archive, colour, labels or reminder for a note. Works with view access too,
    and never changes the note for anyone else."""
    data = {k: v for k, v in (request.get_json(silent=True) or {}).items() if k in PERSONAL_FIELDS}
    write_lock()
    note = _get_note(user, note_id, "view")
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    now = utcnow()
    target = note.settings_for(user)
    if apply_personal(target, data, now) and target is note:
        note.updated_at = now
        _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


JUST_SET = timedelta(minutes=1)


def _typed_in(note):
    """Whether the newest change of the note came from live editing."""
    live = db.session.get(NoteLiveDoc, note.id)
    return live is not None and live.updated_at == note.updated_at


def _upsert(user, note, data, note_id=None):
    now = utcnow()
    if note is None:
        note = Note(id=note_id, user_id=user.id)
        created = parse_dt(data.get("created_at"), "created_at")
        note.created_at = min(created, now) if created else now
        note.title, note.content, note.tags_json = "", "", "[]"
        _apply(note, data, now, is_new=True)
        if note.reminder_at and note.reminder_at < note.updated_at - PAST_REMINDER:
            note.reminder_sent_at = now
        db.session.add(note)
        db.session.commit()
        return jsonify(note.to_dict()), 201
    owner = note.user_id == user.id
    client_updated = parse_dt(data.get("updated_at"), "updated_at")
    older = bool(client_updated and client_updated < note.updated_at)
    if owner and not note.purged:
        data, made_from_this = check_edit(note, data)
        if made_from_this and older:
            # Its text counts whatever the clocks say; the note's settings were changed since.
            data, older = {k: data[k] for k in LOCKED_TEXT if k in data}, False
    if note.purged or older:
        # Server copy is newer (or permanently deleted): keep it and return it, except for
        # - text the client changed from a base it names: merged in, so an older offline edit isn't dropped;
        # - what the owner has just set (the trash, a label...) while people type in the note: every letter makes the
        #   note newer, and says nothing about its settings. (A lock names its base: see check_edit.)
        base_c = data.get("base_content")
        fields = ()
        if not note.purged and note.encrypted and data.get("encrypted"):
            # (An earlier version of the web app: the text it replaces with ours is still in History.)
            _add_version(note, now, "", "", ciphertext(data["encrypted"]))
            db.session.commit()
        if (not note.purged and not note.encrypted and isinstance(base_c, str) and "content" in data
                and str(data.get("content") or "") != base_c and note.permission_for(user) in ("owner", "edit")):
            fields += ("title", "content", "base_title", "base_content", "sent_hashes")
        if not note.purged and owner and client_updated > now - JUST_SET and _typed_in(note):
            fields += (*PERSONAL_FIELDS, "is_template", "deleted")
        if fields:
            _apply(note, {k: data[k] for k in fields if k in data}, now, owner=owner)
            note.updated_at = max(note.updated_at, now)
            db.session.commit()
        if not note.purged and not owner:
            # A collaborator's own settings are theirs alone, so the note's age doesn't decide them.
            mine = note.settings_for(user)
            if mine is not None and apply_personal(mine, data, now):
                db.session.commit()
        return jsonify(note.to_dict()), 200
    _apply(note, data, now, owner=owner, mine=None if owner else note.settings_for(user))
    db.session.commit()
    return jsonify(note.to_dict()), 200


@bp.delete("/notes/<note_id>")
@login_required
def delete_note(user, note_id):
    note = _get_owned(user, note_id)
    write_lock(note)
    now = utcnow()
    if request.args.get("permanent", "").lower() in ("1", "true"):
        delete_for_good(note, now)
    else:
        if note.deleted_at is None:
            note.deleted_at = now
        note.updated_at = now
        _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


@bp.delete("/notes/<note_id>/permanent")
@login_required
def delete_permanent(user, note_id):
    note = _get_owned(user, note_id)
    write_lock(note)
    delete_for_good(note, utcnow())
    db.session.commit()
    return jsonify(note.to_dict())


# ---- trash -----------------------------------------------------------------

def _trash_query(user):
    return Note.query.filter(
        Note.user_id == user.id, Note.deleted_at.isnot(None), Note.purged.is_(False)
    )


def purge_expired_trash(now=None):
    now = now or utcnow()
    cutoff = now - timedelta(days=current_app.config["TRASH_RETENTION_DAYS"])
    expired = Note.query.filter(
        Note.deleted_at.isnot(None), Note.deleted_at < cutoff, Note.purged.is_(False)
    ).all()
    for note in expired:
        purge(note, now)
    if expired:
        db.session.commit()
    return len(expired)


@bp.get("/trash")
@login_required
def list_trash(user):
    days = current_app.config["TRASH_RETENTION_DAYS"]
    out = note_dicts(_trash_query(user).order_by(Note.deleted_at.desc()), user)
    for d in out:
        d["purge_at"] = iso(parse_dt(d["deleted_at"]) + timedelta(days=days))
    return jsonify({"notes": out, "retention_days": days})


@bp.delete("/trash")
@login_required
def empty_trash(user):
    now = utcnow()
    notes = _trash_query(user).all()
    for n in notes:
        purge(n, now)
    db.session.commit()
    return jsonify({"purged": len(notes)})


@bp.post("/notes/<note_id>/restore")
@login_required
def restore_note(user, note_id):
    note = _get_owned(user, note_id)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    now = utcnow()
    note.deleted_at = None
    note.updated_at = now
    _touch(note, now)
    db.session.commit()
    return jsonify(note.to_dict())


# ---- versions --------------------------------------------------------------

@bp.get("/notes/<note_id>/versions")
@login_required
def list_versions(user, note_id):
    """?brief=1 gives only how a version with content begins (preview): fifty versions of a long note are megabytes."""
    versions = [v.to_dict() for v in _get_note(user, note_id).versions.all()]
    if request.args.get("brief", "").lower() in ("1", "true"):
        for v in filter(lambda v: v["content"], versions):
            v["preview"] = v.pop("content")[:200]
    return jsonify({"versions": versions})


def _get_version(note, version_id):
    v = db.session.get(NoteVersion, version_id)
    if v is None or v.note_id != note.id:
        raise APIError("Version not found", 404)
    return v


@bp.get("/notes/<note_id>/versions/<int:version_id>")
@login_required
def get_version(user, note_id, version_id):
    note = _get_note(user, note_id)
    return jsonify(_get_version(note, version_id).to_dict())


@bp.post("/notes/<note_id>/versions/<int:version_id>/restore")
@login_required
def restore_version(user, note_id, version_id):
    from .services import notes as service

    return jsonify(service.restore_version(user, _get_note(user, note_id, "edit"), version_id).to_dict())


# ---- sharing ---------------------------------------------------------------

def _share_url(share_id):
    return f"{current_app.config['FRONTEND_URL']}/s/{share_id}"


@bp.post("/notes/<note_id>/share")
@login_required
def share_note(user, note_id):
    from .services.notes import share_link

    note = _get_owned(user, note_id)
    share_id = share_link(user, note, True)
    return jsonify({"share_id": share_id, "url": _share_url(share_id), "note": note.to_dict()})


@bp.delete("/notes/<note_id>/share")
@login_required
def unshare_note(user, note_id):
    from .services.notes import share_link

    note = _get_owned(user, note_id)
    share_link(user, note, False)
    return jsonify(note.to_dict())


@bp.get("/shared/<share_id>")
def get_shared(share_id):
    note = Note.query.filter_by(share_id=share_id).first()
    if note is None or note.deleted_at is not None or note.encrypted or not note.user.is_active:
        raise APIError("Shared note not found", 404)
    return jsonify({
        "title": note.title,
        "content": note.content,
        "image_sizes": note.image_sizes,
        "tags": note.tags,
        "updated_at": iso(note.updated_at),
        "author_name": note.user.display_name or note.user.username,
        "author": note.user.display_name or note.user.username,
    })


# ---- tags & folders --------------------------------------------------------

def _live_notes(user):
    return Note.query.filter(Note.user_id == user.id, Note.deleted_at.is_(None)).all()


@bp.get("/tags")
@bp.get("/folders")
@login_required
def list_tags(user):
    tags, folders = {}, {}
    for n in _live_notes(user):
        for t in n.tags:
            tags[t] = tags.get(t, 0) + 1
    for c in _my_collaborations(user):
        for t in c.tags:
            tags[t] = tags.get(t, 0) + 1
    return jsonify({
        "tags": [{"name": k, "count": v} for k, v in sorted(tags.items(), key=lambda x: x[0].lower())],
        "folders": [{"name": k, "count": v} for k, v in sorted(folders.items(), key=lambda x: x[0].lower())],
    })


def _my_collaborations(user, live=True):
    """The user's NoteCollaborator rows (their own settings for notes shared with them)."""
    q = NoteCollaborator.query.join(Note, Note.id == NoteCollaborator.note_id).filter(
        NoteCollaborator.user_id == user.id, Note.purged.is_(False))
    if live:
        q = q.filter(Note.deleted_at.is_(None))
    return q.all()


def _all_user_notes(user):
    return Note.query.filter(Note.user_id == user.id, Note.purged.is_(False)).all()


@bp.post("/tags/rename")
@bp.post("/folders/rename")
@login_required
def rename_tag(user):
    """Rename a label (case-insensitive). Nested labels ("old/child") are renamed too."""
    from .services.notes import rename_label

    data = request.get_json(silent=True) or {}
    return jsonify({"updated": rename_label(user, data.get("from"), data.get("to"))})


@bp.delete("/tags/<path:name>")
@bp.delete("/folders/<path:name>")
@login_required
def delete_tag(user, name):
    """Remove a label from all notes (case-insensitive). ?recursive=true also removes "name/..." labels."""
    lo = name.strip().lower()
    recursive = request.args.get("recursive", "").lower() in ("1", "true")
    write_lock()
    now, n_changed = utcnow(), 0
    for n in _all_user_notes(user):
        tags = [t for t in n.tags if t.lower() != lo and not (recursive and t.lower().startswith(lo + "/"))]
        if tags != n.tags:
            n.tags = tags
            n.updated_at = now
            _touch(n, now)
            n_changed += 1
    for c in _my_collaborations(user, live=False):
        tags = [t for t in c.tags if t.lower() != lo and not (recursive and t.lower().startswith(lo + "/"))]
        if tags != c.tags:
            c.tags = tags
            c.settings_at = now
            n_changed += 1
    db.session.commit()
    return jsonify({"updated": n_changed})


# ---- collaboration ---------------------------------------------------------

@bp.get("/notes/<note_id>/collaborators")
@login_required
def list_collaborators(user, note_id):
    note = _get_note(user, note_id)
    owner = note.user
    return jsonify({
        "owner": {"user_id": owner.id, "username": owner.username, "display_name": owner.display_name},
        "collaborators": [c.to_dict() for c in note.collaborators.order_by(NoteCollaborator.created_at).all()],
    })


@bp.post("/notes/<note_id>/collaborators")
@login_required
def add_collaborator(user, note_id):
    from .services.notes import add_collaborator as add

    note = _get_owned(user, note_id)
    data = request.get_json(silent=True) or {}
    c, created = add(user, note, data.get("username"), data.get("permission", "edit"))
    return jsonify(c.to_dict()), 201 if created else 200


@bp.delete("/notes/<note_id>/collaborators/<int:user_id>")
@login_required
def remove_collaborator(user, note_id, user_id):
    from .services.notes import remove_collaborator as remove

    remove(user, _get_note(user, note_id), user_id)
    return jsonify({"ok": True})


PRESENCE_WINDOW = 10


@bp.post("/notes/<note_id>/presence")
@login_required
def presence(user, note_id):
    write_lock()
    note = _get_note(user, note_id)
    now = utcnow()
    p = db.session.get(NotePresence, (note.id, user.id))
    if p is None:
        db.session.add(NotePresence(note_id=note.id, user_id=user.id, last_seen=now))
    else:
        p.last_seen = now
    cutoff = now - timedelta(seconds=PRESENCE_WINDOW)
    NotePresence.query.filter(NotePresence.last_seen < now - timedelta(minutes=10)).delete()
    db.session.commit()
    rows = NotePresence.query.filter(
        NotePresence.note_id == note.id, NotePresence.user_id != user.id, NotePresence.last_seen >= cutoff
    ).all()
    editors = []
    for r in rows:
        u = db.session.get(User, r.user_id)
        if u:
            editors.append({"user_id": u.id, "username": u.username, "display_name": u.display_name or u.username})
    return jsonify({"note": note.to_dict(), "editors": editors, "server_time": iso(now)})


@bp.delete("/notes/<note_id>/presence")
@login_required
def leave_presence(user, note_id):
    NotePresence.query.filter_by(note_id=_valid_id(note_id), user_id=user.id).delete()
    db.session.commit()
    return jsonify({"ok": True})


# ---- bulk actions ----------------------------------------------------------

# Access each action needs. The "view" ones change only the caller's own settings (PERSONAL_FIELDS).
BULK_ACTIONS = {
    "archive": "view", "unarchive": "view", "pin": "view", "unpin": "view", "color": "view",
    "add_tags": "view", "remove_tags": "view", "set_folder": "owner",
    "delete": "owner", "restore": "owner", "purge": "owner",
}


@bp.post("/notes/bulk")
@login_required
def bulk(user):
    data = request.get_json(silent=True) or {}
    ids, action, value = data.get("ids"), data.get("action"), data.get("value")
    if not isinstance(ids, list) or not ids:
        raise APIError("ids must be a non-empty array")
    if len(ids) > 500:
        raise APIError("At most 500 notes per request")
    if action not in BULK_ACTIONS:
        raise APIError("Unknown action. Use one of: " + ", ".join(BULK_ACTIONS))
    if action in ("add_tags", "remove_tags"):
        value = clean_tags(value if isinstance(value, list) else [value] if isinstance(value, str) else None)
    if action == "set_folder":
        value = clean_folder(value)
    if action == "color" and value is not None and not isinstance(value, str):
        raise APIError("value must be a colour string or null")
    write_lock()
    now = utcnow()
    updated, errors = [], []
    for raw in ids:
        try:
            note = _get_note(user, raw, BULK_ACTIONS[action])
            if note.purged:
                raise APIError("Note was permanently deleted", 410)
            if BULK_ACTIONS[action] == "view":
                target = note.settings_for(user)
                if action in ("archive", "unarchive"):
                    change = {"archived": action == "archive"}
                elif action in ("pin", "unpin"):
                    change = {"pinned": action == "pin"}
                elif action == "color":
                    change = {"color": value}
                elif action == "add_tags":
                    change = {"tags": target.tags + value}
                else:
                    drop = {v.lower() for v in value}
                    change = {"tags": [t for t in target.tags if t.lower() not in drop]}
                apply_personal(target, change, now)
                if target is not note:
                    updated.append(note)
                    continue
            elif action == "set_folder":
                note.tags = fold_folder(note.tags, value)
                note.folder = None
            elif action == "delete":
                note.deleted_at = note.deleted_at or now
            elif action == "restore":
                note.deleted_at = None
            elif action == "purge":
                purge(note, now)
            note.updated_at = now
            _touch(note, now)
            updated.append(note)
        except APIError as e:
            errors.append({"id": str(raw), "error": e.message, "status": e.status})
    db.session.commit()
    return jsonify({"notes": [n.to_dict() for n in prefetch_notes(updated, user)], "errors": errors})


# ---- links & backlinks -----------------------------------------------------

def _live_accessible(user):
    return _accessible_query(user).filter(Note.deleted_at.is_(None), Note.encrypted.is_(None))


@bp.get("/notes/<note_id>/backlinks")
@login_required
def backlinks(user, note_id):
    from .services.notes import backlinks as find

    note = _get_note(user, note_id)
    return jsonify({"notes": [{"id": n.id, "title": n.title, "updated_at": iso(n.updated_at)}
                              for n in find(user, note)]})


@bp.get("/notes/resolve")
@login_required
def resolve(user):
    title = (request.args.get("title") or "").strip()
    if not title:
        raise APIError("title is required")
    try:
        nid = str(uuid.UUID(title))
        n = db.session.get(Note, nid)
        if n and n.permission_for(user) and n.deleted_at is None:
            return jsonify(n.to_dict())
    except ValueError:
        pass
    n = _live_accessible(user).filter(db.func.lower(Note.title) == title.lower()) \
        .order_by(Note.updated_at.desc()).first()
    if n is None:
        raise APIError("No note with that title", 404)
    return jsonify(n.to_dict())


# ---- calendar --------------------------------------------------------------

def calendar_queries(user, start, end):
    """(query for notes with reminders in the range, query for notes created or edited in it)."""
    base = _accessible_query(user).filter(Note.deleted_at.is_(None))
    when = mine_col(user, "reminder_at")
    reminders = with_personal(base, user).filter(when >= start, when <= end).order_by(when)
    notes = base.filter(db.or_(Note.created_at.between(start, end), Note.updated_at.between(start, end))) \
        .order_by(Note.updated_at.desc()).limit(1000)
    return reminders, notes


def calendar_range(user, start, end):
    """(notes with reminders in the range, notes created or edited in it), as Note objects."""
    reminders, notes = calendar_queries(user, start, end)
    return prefetch_notes(reminders.all(), user), prefetch_notes(notes.all(), user)


@bp.get("/calendar")
@login_required
@requires_module("calendar")
def calendar(user):
    now = utcnow()
    start = parse_dt(request.args.get("from"), "from") or (now - timedelta(days=31))
    end = parse_dt(request.args.get("to"), "to") or (now + timedelta(days=31))
    if end < start:
        raise APIError("'to' must be after 'from'")
    if end - start > timedelta(days=400):
        raise APIError("Range is limited to 400 days")
    reminders, notes = calendar_queries(user, start, end)
    return jsonify({
        "from": iso(start), "to": iso(end),
        "reminders": note_dicts(reminders, user),
        "notes": note_dicts(notes, user),
    })
