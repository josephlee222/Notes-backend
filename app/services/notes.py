"""Note operations shared by the REST API and the MCP server."""
import base64
import binascii
import io
import json
import os
import uuid
from datetime import timedelta

from flask import current_app

from ..extensions import db, write_lock
from ..models import (AccessRevocation, Image, Note, NoteCollaborator, NoteComment, NotePresence, NoteVersion, User,
                      iso, new_share_id, prefetch_notes, utcnow)
from ..utils import APIError, write_upload


def _json_like(value):
    return json.dumps(value).replace("%", r"\%")


def _like(term):
    return "%" + term.replace("%", r"\%").replace("_", r"\_") + "%"


def _under(col, label):
    """The label itself or one nested under it ("Board" and "Board/Done") in a column of labels, whatever the case."""
    exact = json.dumps(label).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    tags = db.func.lower(col)
    return db.or_(tags.like(f"%{exact}%", escape="\\"), tags.like(f"%{exact[:-1]}/%", escape="\\"))


def filter_notes(q, label=None, folder=None, text=None, archived=None, is_template=None, viewer=None, nested=False):
    """Apply the list/search filters used by GET /api/notes and the MCP search tool.

    viewer: whose labels and archive state count (a collaborator has their own); default the note's owner's.
    nested: label also finds notes with a label under it.
    """
    tags_col, archived_col = Note.tags_json, Note.archived
    if viewer is not None and (label or folder or archived is not None):
        from ..notes import mine_col, with_personal
        q = with_personal(q, viewer)
        tags_col, archived_col = mine_col(viewer, "tags_json"), mine_col(viewer, "archived")
    if label:
        q = q.filter(_under(tags_col, label) if nested else tags_col.like(f"%{_json_like(label)}%"))
    if folder:
        q = q.filter(tags_col.like(f"%{_json_like(folder)}%"))
    if archived is not None:
        q = q.filter(archived_col.is_(bool(archived)) if viewer is None else archived_col == bool(archived))
    if is_template is not None:
        q = q.filter(Note.is_template.is_(bool(is_template)))
    if text:
        from .. import search_index
        terms = text.replace("\0", " ").split()[:10]
        q = q.filter(Note.encrypted.is_(None))
        # Terms of 3+ characters go through the full-text index when there is one; shorter ones (and every
        # term without the index) scan with LIKE. Both match substrings, case-insensitively.
        indexed = [t for t in terms if len(t) >= search_index.MIN_TERM] if search_index.available() else []
        if indexed:
            q = q.filter(db.literal_column("notes.rowid").in_(search_index.matching_rowids(indexed)))
        for term in terms:
            if term in indexed:
                continue
            like = _like(term)
            q = q.filter(db.or_(
                Note.title.ilike(like, escape="\\"), Note.content.ilike(like, escape="\\"),
                Note.tags_json.ilike(like, escape="\\"), Note.ocr_text.ilike(like, escape="\\")))
    return q


def has_label(tags, label):
    lo = label.lower()
    return any(t.lower() == lo or t.lower().startswith(lo + "/") for t in tags)


def in_labels(note, labels):
    """True if labels is None (no limit) or the note carries one of them or a label nested under one."""
    return labels is None or any(has_label(note.tags, lab) for lab in labels)


def filter_labels_any(q, labels):
    """SQL version of in_labels: notes carrying one of labels, or a label nested under one."""
    if labels is None:
        return q
    if not labels:
        return q.filter(db.false())
    conds = []
    for lab in labels:
        exact = json.dumps(lab.lower())  # '"work"', as the label appears in the stored JSON list
        exact = exact.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conds.append(db.func.lower(Note.tags_json).like(f"%{exact}%", escape="\\"))
        conds.append(db.func.lower(Note.tags_json).like(f"%{exact[:-1]}/%", escape="\\"))
    return q.filter(db.or_(*conds))


def is_locked(note):
    """Locked (PIN) or encrypted notes: their text is never handed to AI apps."""
    return bool(note.encrypted or note.locked)


def accessible_query(user):
    from ..notes import _accessible_query
    return _accessible_query(user)


def get_note(user, note_id, need="view"):
    from ..notes import _get_note
    return _get_note(user, note_id, need)


def search(user, text=None, label=None, archived=None, is_template=None, shared_with_me=None, updated_after=None,
           limit=20, offset=0, within_labels=None, title=None, nested=False):
    q = accessible_query(user).filter(Note.deleted_at.is_(None), Note.purged.is_(False))
    q = filter_labels_any(q, within_labels)
    if title:
        q = q.filter(Note.encrypted.is_(None), Note.title.ilike(_like(title), escape="\\"))
    if text:
        # Locked notes never match text search; they only show up in plain listings.
        q = q.filter(Note.locked.is_(False))
    q = filter_notes(q, label=label, text=text, archived=archived, is_template=is_template, viewer=user,
                     nested=nested)
    if shared_with_me is True:
        q = q.filter(Note.user_id != user.id)
    elif shared_with_me is False:
        q = q.filter(Note.user_id == user.id)
    if updated_after is not None:
        q = q.filter(Note.edited_at > updated_after)
    total = q.count()
    notes = q.order_by(Note.pinned.desc(), Note.edited_at.desc()).offset(offset).limit(limit).all()
    return prefetch_notes(notes, user), total


def labels(user, within_labels=None):
    counts = {}
    for n in Note.query.filter(Note.user_id == user.id, Note.deleted_at.is_(None), Note.purged.is_(False)).all():
        if not in_labels(n, within_labels):
            continue
        for t in n.tags:
            counts[t] = counts.get(t, 0) + 1
    if within_labels is None:
        from ..notes import _my_collaborations
        for c in _my_collaborations(user):
            for t in c.tags:
                counts[t] = counts.get(t, 0) + 1
    return sorted(counts.items(), key=lambda x: x[0].lower())


def create(user, data, source=None, app_name=None):
    """Create a note owned by the user from a dict of fields (title, content, tags, colour...).

    app_name: the AI app (MCP grant name) creating it, stored once as created_by_app.
    """
    from ..notes import _apply
    now = utcnow()
    note = Note(id=str(uuid.uuid4()), user_id=user.id, created_at=now,
                created_by_app=str(app_name)[:255] if app_name else None)
    note.title, note.content, note.tags_json = "", "", "[]"
    _apply(note, data, now, is_new=True)
    db.session.add(note)
    db.session.commit()
    return note


def edit(user, note, data, source=None):
    """Apply field changes to a note the user can edit, saving a version first when the text changes. A new text
    was worked out from the note as the caller read it: if someone saved it since, both changes are kept."""
    from ..notes import _apply, owner_fields_changed, snapshot
    if "content" in data and "base_content" not in data and not note.encrypted:
        data = {**data, "base_title": note.title, "base_content": note.content}
    write_lock(note)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    if note.user_id != user.id:
        changed = owner_fields_changed(note, data)
        if changed:
            raise APIError("Only the owner can change " + ", ".join(k.replace("_", " ") for k in changed)
                           + " on this note", 403)
    now = utcnow()
    if source and (("title" in data and data["title"] != note.title)
                   or ("content" in data and data["content"] != note.content)):
        snapshot(note, now, force=True, source=source)
    owner = note.user_id == user.id
    _apply(note, data, now, owner=owner, mine=None if owner else note.settings_for(user))
    db.session.commit()
    return note


def organise(user, notes, data, add=(), remove=()):
    """Change how several notes are organised for this person (PERSONAL_FIELDS; labels as ones to add and ones to
    remove, whatever their case), in one save. Leaves shared notes as they are for everyone else."""
    from ..notes import _touch, apply_personal
    targets = [(note, note.settings_for(user)) for note in notes]
    # Labels are added to and taken from the ones there are, so read them again where nobody can change them any more.
    write_lock(*(target for _, target in targets if target is not None))
    now = utcnow()
    gone = {t.strip().lower() for t in remove}
    for note, target in targets:
        if target is None:
            continue
        fields = dict(data)
        if add or gone:
            fields["tags"] = [t for t in target.tags if t.lower() not in gone] + list(add)
        if apply_personal(target, fields, now) and target is note:
            note.updated_at = now
            _touch(note, now)
    db.session.commit()


def trash(user, note):
    if note.user_id != user.id:
        raise APIError("Only the owner can move this note to the trash", 403)
    now = utcnow()
    if note.deleted_at is None:
        note.deleted_at = now
    note.updated_at = now
    note.synced_at = now
    return note


def restore(user, note):
    if note.user_id != user.id:
        raise APIError("Only the owner can restore this note", 403)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    now = utcnow()
    note.deleted_at = None
    note.updated_at = now
    note.synced_at = now
    db.session.commit()
    return note


def versions_for(user, note):
    """The old versions of a note this person may read and restore, newest first (a query). That takes edit rights, and
    someone it is shared with has those from after they were added: what was taken out before is not theirs to see."""
    if note.permission_for(user) not in ("owner", "edit"):
        raise APIError("You only have view access", 403)
    if note.user_id == user.id:
        return note.versions
    return note.versions.filter(NoteVersion.created_at > note.settings_for(user).created_at)


def version_for(user, note, version_id):
    v = versions_for(user, note).filter(NoteVersion.id == version_id).first()
    if v is None:
        raise APIError("Version not found", 404)
    return v


def restore_version(user, note, version_id, source=None):
    from ..notes import refresh_ocr_text, snapshot
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    v = version_for(user, note, version_id)
    write_lock(note)
    if bool(v.encrypted) != bool(note.encrypted):
        raise APIError("This version can't be restored: the note was locked or unlocked since", 409)
    now = utcnow()
    snapshot(note, now, force=True, source=source)
    note.title, note.content, note.encrypted = v.title, v.content, v.encrypted
    refresh_ocr_text(note)
    note.updated_at = note.edited_at = now
    note.synced_at = now
    db.session.commit()
    return note


def rename_label(user, old, new):
    """Rename a label (case-insensitive) on all the user's notes; nested "old/child" labels follow."""
    from ..notes import MAX_TAG, clean_tags
    old = old.strip() if isinstance(old, str) else ""
    new = clean_tags([new]) if isinstance(new, str) else []
    if not old or not new:
        raise APIError("Both 'from' and 'to' are required")
    new = new[0]
    lo = old.lower()
    write_lock()
    now, changed = utcnow(), 0
    from ..notes import _my_collaborations

    def renamed(tags):
        out = []
        for t in tags:
            if t.lower() == lo:
                t = new
            elif t.lower().startswith(lo + "/"):
                t = new + t[len(old):]
                if len(t) > MAX_TAG:
                    raise APIError(f"That name is too long for the labels nested under it (at most {MAX_TAG} "
                                   "characters with everything above them)")
            out.append(t)
        return clean_tags(out)

    for n in Note.query.filter(Note.user_id == user.id, Note.purged.is_(False)).all():
        tags = renamed(n.tags)
        if tags != n.tags:
            n.tags = tags
            n.updated_at = now
            n.synced_at = now
            changed += 1
    for c in _my_collaborations(user, live=False):  # the user's own labels on notes shared with them
        tags = renamed(c.tags)
        if tags != c.tags:
            c.tags = tags
            c.settings_at = now
            changed += 1
    from ..label_prefs import rename_in_prefs
    rename_in_prefs(user, old, new)
    db.session.commit()
    return changed


def backlinks(user, note):
    from ..notes import WIKI_LINK, _live_accessible
    pats = ["%[[" + note.id + "%"]
    if note.title and not note.encrypted:
        pats.append("%[[" + note.title.replace("%", r"\%").replace("_", r"\_") + "%")
    q = _live_accessible(user).filter(Note.id != note.id, db.or_(*[Note.content.ilike(p, escape="\\") for p in pats]))
    out = []
    targets = {note.id.lower(), (note.title or "").strip().lower()} - {""}
    for n in q.order_by(Note.edited_at.desc()).limit(200).all():
        found = {m.strip().lower() for m in WIKI_LINK.findall(n.content or "")}
        if found & targets:
            out.append(n)
    return out


# ---- comments ----------------------------------------------------------------

MAX_COMMENT = 5000


def comment_note(user, note_id, need="view"):
    note = get_note(user, note_id, need)
    if note.encrypted:
        raise APIError("Encrypted notes cannot have comments", 409)
    if note.purged:
        raise APIError("Note was permanently deleted", 410)
    return note


def add_comment(user, note, body, anchor=None):
    body = str(body or "").strip()
    if not body:
        raise APIError("Comment cannot be empty")
    if len(body) > MAX_COMMENT:
        raise APIError(f"Comments are limited to {MAX_COMMENT} characters")
    if anchor is not None and not isinstance(anchor, str):
        raise APIError("anchor must be a string")
    if note.comments.filter(NoteComment.deleted_at.is_(None)).count() >= 1000:
        raise APIError("This note has too many comments", 400)
    now = utcnow()
    c = NoteComment(note_id=note.id, user_id=user.id, body=body, anchor=(anchor or None) and anchor[:500],
                    created_at=now, updated_at=now)
    db.session.add(c)
    note.synced_at = now  # so other devices see the new comment_count on their next sync
    db.session.commit()
    return c


def set_comment_resolved(user, note, comment_id, resolved):
    c = db.session.get(NoteComment, comment_id)
    if c is None or c.note_id != note.id or c.deleted_at is not None:
        raise APIError("Comment not found", 404)
    if note.permission_for(user) not in ("owner", "edit"):
        raise APIError("Only the owner or editors can resolve comments", 403)
    c.resolved = bool(resolved)
    c.updated_at = utcnow()
    db.session.commit()
    return c


# ---- sharing -----------------------------------------------------------------

def add_collaborator(user, note, username, permission="edit"):
    if note.user_id != user.id:
        raise APIError("Only the owner can do that", 403)
    if note.deleted_at is not None:
        raise APIError("Cannot share a deleted note", 400)
    if note.encrypted:
        raise APIError("Encrypted notes cannot have collaborators", 409)
    if permission not in ("edit", "view"):
        raise APIError("permission must be 'edit' or 'view'")
    username = str(username or "").strip()
    write_lock(note)  # the same person added twice at once is added once
    other = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if other is None or not other.is_active:
        raise APIError("User not found", 404)
    if other.id == user.id:
        raise APIError("You already own this note", 400)
    now = utcnow()
    c = note.collaborators.filter_by(user_id=other.id).first()
    created = c is None
    if created:
        c = NoteCollaborator(note_id=note.id, user_id=other.id, permission=permission, created_at=now)
        db.session.add(c)
    else:
        c.permission = permission
    note.synced_at = now
    db.session.commit()
    return c, created


def remove_collaborator(user, note, user_id):
    if note.user_id != user.id and user_id != user.id:
        raise APIError("Only the owner can remove other collaborators", 403)
    c = note.collaborators.filter_by(user_id=user_id).first()
    if c is None:
        raise APIError("Collaborator not found", 404)
    now = utcnow()
    db.session.delete(c)
    db.session.add(AccessRevocation(note_id=note.id, user_id=user_id, created_at=now))
    NotePresence.query.filter_by(note_id=note.id, user_id=user_id).delete()
    note.synced_at = now
    db.session.commit()


def share_link(user, note, enabled):
    if note.user_id != user.id:
        raise APIError("Only the owner can do that", 403)
    now = utcnow()
    if enabled:
        if note.deleted_at is not None:
            raise APIError("Cannot share a deleted note", 400)
        if note.encrypted:
            raise APIError("Encrypted notes cannot be shared publicly", 409)
        if not note.share_id:
            note.share_id = new_share_id()
            note.synced_at = now
    elif note.share_id:
        note.share_id = None
        note.synced_at = now
    db.session.commit()
    return note.share_id


def share_url(share_id):
    return f"{current_app.config['FRONTEND_URL']}/s/{share_id}"


# ---- uploads -----------------------------------------------------------------

def save_upload(user, stream, original_name, allow_files=False):
    """Validate and store an uploaded image or audio file from a binary stream. Returns the Image row.

    allow_files: also accept any other file (a PDF, document, archive...) as an attachment.
    """
    from ..thumbs import measure, open_picture
    from ..uploads import ALLOWED_FORMATS, AUDIO_TYPES, file_type, sniff_audio
    head = stream.read(16)
    stream.seek(0)
    audio_ext = sniff_audio(head)
    if audio_ext:
        ext, mime = audio_ext, AUDIO_TYPES[audio_ext]
    else:
        fmt = None
        if not head.startswith(b"%PDF"):
            try:
                with open_picture(stream) as im:
                    fmt = im.format
                    im.verify()
            except Exception:
                fmt = None
            stream.seek(0)
        if fmt in ALLOWED_FORMATS:
            ext, mime = ALLOWED_FORMATS[fmt]
        elif allow_files:
            ext, mime = file_type(original_name, head)
        elif fmt:
            raise APIError("Unsupported image type (jpeg, png, gif, webp only)", 415)
        else:
            raise APIError("Unsupported file: upload an image (jpeg, png, gif, webp) or audio "
                           "(webm, ogg, m4a/mp4, mp3, wav)", 415)
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size > current_app.config["MAX_CONTENT_LENGTH"]:
        raise APIError("File is too large", 413)
    if user.storage_quota is not None and user.storage_used + size > user.storage_quota:
        raise APIError("Storage quota exceeded", 413)
    image_id = str(uuid.uuid4())
    filename = f"{image_id}.{ext}"
    folder = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename)
    write_upload(stream, path)
    dims = measure(path) if mime.startswith("image/") else None
    img = Image(
        id=image_id, user_id=user.id, filename=filename,
        original_name=os.path.basename(original_name or filename)[:255], mime_type=mime,
        size=os.path.getsize(path),
        width=dims[0] if dims else None, height=dims[1] if dims else None,
        ocr_status="pending" if (mime.startswith("image/") and current_app.config["OCR_ENABLED"]) else "skipped",
    )
    db.session.add(img)
    db.session.commit()
    if mime.startswith("image/"):
        from ..thumbs import make_all_later
        make_all_later(img)  # resized copies for lists and previews, after the response
    return img


def save_base64_image(user, data_b64, filename):
    if not isinstance(data_b64, str) or not data_b64:
        raise APIError("data must be base64 text")
    if data_b64.startswith("data:") and "," in data_b64:
        data_b64 = data_b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(data_b64, validate=False)
    except (binascii.Error, ValueError):
        raise APIError("data is not valid base64")
    if not raw:
        raise APIError("data is empty")
    img = save_upload(user, io.BytesIO(raw), filename or "image")
    if not (img.mime_type or "").startswith("image/"):
        raise APIError("Only images can be uploaded here", 415)
    return img


# ---- reminders ---------------------------------------------------------------

def reminders_between(user, start, end):
    from ..notes import mine_col, with_personal
    when = mine_col(user, "reminder_at")  # a collaborator's reminders are their own
    base = with_personal(accessible_query(user).filter(Note.deleted_at.is_(None)), user)
    return prefetch_notes(base.filter(when >= start, when <= end).order_by(when).all(), user)


def trash_list(user):
    days = current_app.config["TRASH_RETENTION_DAYS"]
    notes = Note.query.filter(Note.user_id == user.id, Note.deleted_at.isnot(None), Note.purged.is_(False)) \
        .order_by(Note.deleted_at.desc()).all()
    return [(n, n.deleted_at + timedelta(days=days)) for n in notes]


__all__ = ["filter_notes", "is_locked", "search", "labels", "create", "edit", "trash", "restore", "iso"]
