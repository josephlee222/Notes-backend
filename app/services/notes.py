"""Note operations shared by the REST API and the MCP server."""
import base64
import binascii
import io
import os
import uuid
from collections import Counter, defaultdict, namedtuple
from datetime import timedelta
from itertools import accumulate

from flask import current_app

from .. import repeat
from ..extensions import db, write_lock
from ..labels import has_label, labelled, moved, read as read_labels, renamed, under
from ..models import (AccessRevocation, Image, Note, NoteCollaborator, NoteComment, NotePresence, NoteVersion,
                      iso, new_share_id, prefetch_notes, utcnow)
from ..utils import APIError, find_user, write_upload


def filter_notes(q, viewer, label=None, text=None, archived=None, is_template=None, nested=True, within=None):
    """Apply the list/search filters used by GET /api/notes and the MCP search tool.

    viewer: whose labels and archive state count: a collaborator has their own (order by theirs with mine_col).
    nested=False: only notes with label itself, not ones with a label under it.
    within: only notes with one of these labels or one under it (the limit of an AI connection).
    """
    from ..notes import mine_col, with_personal
    q, tags = with_personal(q, viewer), mine_col(viewer, "tags_json")
    if label:
        q = q.filter(labelled(tags, label, nested))
    if within is not None:
        q = q.filter(db.or_(db.false(), *(labelled(tags, name) for name in within)))
    if archived is not None:
        q = q.filter(mine_col(viewer, "archived") == bool(archived))
    if is_template is not None:
        q = q.filter(Note.is_template.is_(bool(is_template)))
    if text:
        q = q.filter(Note.encrypted.is_(None), *_has_words(viewer, tags, text.replace("\0", " ").split()[:10]))
    return q


def _has_words(viewer, tags, words):
    """Conditions for notes with every word in their title, text, pictures or the viewer's labels (tags)."""
    from .. import search_index as index

    def scanned(word):
        return db.or_(*(found for w in index.widths(word) for found in (
            index.contains(Note.title, w), index.text_contains(Note.content, w),
            index.contains(tags, index.as_stored(w)), index.contains(Note.ocr_text, w))))

    # Words of 3+ characters go through the full-text index when there is one; shorter ones (and every word without
    # the index) scan with LIKE. Both match substrings, whatever the case.
    indexed = [w for w in words if min(map(len, index.widths(w))) >= index.MIN_TERM] if index.available() else []
    found = [scanned(w) for w in words if w not in indexed]
    if indexed:
        # The index knows the labels of a note's owner. A note shared with the viewer is found by the viewer's own.
        found.append(db.case(
            (Note.user_id == viewer.id, db.literal_column("notes.rowid").in_(index.matching_rowids(indexed))),
            else_=db.and_(*map(scanned, indexed))))
    return found


def in_labels(note, labels, viewer):
    """True if labels is None (no limit) or this person has the note under one of them (a collaborator has their own
    labels). The SQL version is filter_notes(within=...)."""
    if labels is None:
        return True
    mine = note.settings_for(viewer)
    return mine is not None and any(has_label(mine.tags, lab) for lab in labels)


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
           limit=20, offset=0, within_labels=None, title=None, nested=True):
    from ..notes import mine_col
    from ..search_index import contains, widths
    q = accessible_query(user).filter(Note.deleted_at.is_(None), Note.purged.is_(False))
    q = filter_notes(q, user, label=label, text=text, archived=archived, is_template=is_template, nested=nested,
                     within=within_labels)
    if text or title:
        # Locked notes never match a search; they only show up in plain listings.
        q = q.filter(Note.locked.is_(False), Note.encrypted.is_(None))
    if title:
        q = q.filter(db.or_(*(contains(Note.title, t) for t in widths(title))))
    if shared_with_me is True:
        q = q.filter(Note.user_id != user.id)
    elif shared_with_me is False:
        q = q.filter(Note.user_id == user.id)
    if updated_after is not None:
        q = q.filter(Note.edited_at > updated_after)
    total = q.count()
    notes = q.order_by(mine_col(user, "pinned").desc(), Note.edited_at.desc()).offset(offset).limit(limit).all()
    return prefetch_notes(notes, user), total


def _labels_per_note(user, within_labels):
    """The user's own labels on each note they can open (within_labels: only the ones an AI connection may see)."""
    own = db.session.query(Note.tags_json).filter(Note.user_id == user.id, Note.deleted_at.is_(None))
    shared = db.session.query(NoteCollaborator.tags_json).join(Note, Note.id == NoteCollaborator.note_id).filter(
        NoteCollaborator.user_id == user.id, Note.deleted_at.is_(None))
    for (stored,) in (*own, *shared):
        tags = read_labels(stored)
        if within_labels is None or any(has_label(tags, lab) for lab in within_labels):
            yield tags


def _by_name(counted):
    return sorted(counted, key=lambda x: x[0].lower())


def labels(user, within_labels=None):
    """[(label, how many notes have it)] of the notes the user can open, by the user's own labels."""
    return _by_name(Counter(t for tags in _labels_per_note(user, within_labels) for t in tags).items())


def labels_with_nested(user, within_labels=None):
    """labels(), but the way a label is used everywhere: it counts the notes under it, with the ones of labels nested under
    it (so Travel is there with the notes of Travel/Japan), and spellings that differ in case are one label."""
    spelled = defaultdict(Counter)
    for tags in _labels_per_note(user, within_labels):
        paths = (path for t in tags for path in accumulate(t.split("/"), "{}/{}".format))
        for key, path in {path.lower(): path for path in paths if path and path[-1] != "/"}.items():
            spelled[key][path] += 1
    return _by_name((names.most_common(1)[0][0], names.total()) for names in spelled.values())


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


def relabelled(tags, add=(), remove=()):
    """These labels with some added and some taken away, whatever their case."""
    from ..notes import clean_tags
    gone = {t.strip().lower() for t in remove}
    return clean_tags([t for t in tags if t.lower() not in gone] + list(add))


def organise(user, notes, data, add=(), remove=()):
    """Change how several notes are organised for this person (PERSONAL_FIELDS; labels as ones to add and ones to
    remove, whatever their case), in one save. Leaves shared notes as they are for everyone else."""
    from ..notes import _touch, apply_personal
    targets = [(note, note.settings_for(user)) for note in notes]
    # Labels are added to and taken from the ones there are, so read them again where nobody can change them any more.
    write_lock(*(target for _, target in targets if target is not None))
    now = utcnow()
    for note, target in targets:
        if target is None:
            continue
        fields = dict(data)
        if add or remove:
            fields["tags"] = relabelled(target.tags, add, remove)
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


def _labelled_by(user, *labels):
    """Everything the user has put one of these labels on: notes, and their own settings for notes shared with them."""
    def on(col):
        return db.or_(*(labelled(col, label) for label in labels))

    return [*Note.query.filter(Note.user_id == user.id, on(Note.tags_json)),
            *NoteCollaborator.query.filter(NoteCollaborator.user_id == user.id, on(NoteCollaborator.tags_json))]


def _change_labels(changes):
    """changes: [(what _labelled_by gave, its labels from now on)]. Returns how many have other ones now."""
    now, changed = utcnow(), 0
    for target, tags in changes:
        if tags == target.tags:
            continue
        target.tags = tags
        if isinstance(target, Note):
            target.updated_at = now
            target.synced_at = now
        else:
            target.settings_at = now
        changed += 1
    return changed


RenamePlan = namedtuple("RenamePlan", "old new changes existing others")


def plan_rename(user, old, new):
    """What rename_label() is going to do, with nothing changed yet.

    old, new: the two names, cleaned. changes: [(what has the old label, see _labelled_by; its labels then)]. existing:
    what has the new label already: the two become one then, and nothing can tell them apart again. others: those of them
    that aren't in the same place under the old one."""
    from ..notes import clean_tags
    old = old.strip() if isinstance(old, str) else ""
    new = clean_tags([new]) if isinstance(new, str) else []
    if not old or not new:
        raise APIError("Both 'from' and 'to' are required")
    new = new[0]
    targets = _labelled_by(user, old, new)

    def met(target):
        """Its labels that the renamed ones are going to join."""
        return [t for t in target.tags if under(t, new) and not under(t, old)]

    existing = [target for target in targets if met(target)]
    return RenamePlan(old, new, [(t, clean_tags([renamed(tag, old, new) for tag in t.tags]))
                                 for t in targets if has_label(t.tags, old)], existing,
                      [t for t in existing if any(not has_label(t.tags, moved(tag, new, old)) for tag in met(t))])


def rename_label(user, old, new):
    """Rename a label (whatever its case) everywhere the user has it; nested "old/child" labels follow, and so do its
    pin and colour. The public notebooks and AI connections that name it follow too, unless the user has other notes
    under the new name: then the two labels become one, and following would publish those notes or show them to the app.

    Returns {"notes": how many changed, "merged": how many other notes had the new label, "notebooks", "apps": how many
    followed}."""
    from ..label_prefs import rename_in_prefs
    from ..label_uses import move
    write_lock(user)
    old, new, changes, _, others = plan_rename(user, old, new)
    changed = _change_labels(changes)
    rename_in_prefs(user, old, new)
    followed = {"notebooks": 0, "apps": 0} if others else move(user, old, new, notebooks=True, apps=True)
    db.session.commit()
    return {"notes": changed, "merged": len(others), "notebooks": followed["notebooks"], "apps": followed["apps"]}


def backlinks(user, note):
    from ..notes import WIKI_LINK
    from ..search_index import contains
    names = [note.id] + ([note.title] if note.title and not note.encrypted else [])
    q = accessible_query(user).filter(Note.deleted_at.is_(None), Note.encrypted.is_(None), Note.id != note.id,
                                      db.or_(*(contains(Note.content, "[[" + n) for n in names)))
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
    now = utcnow()
    c.resolved = bool(resolved)
    c.updated_at = now
    note.synced_at = now  # as for a new one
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
    other = find_user(username)
    if other is None or not other.is_active:
        err = APIError("User not found", 404)
        err.code = "no_user"  # (not to be taken for a note that isn't here yet)
        raise err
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

class QuotaFull(APIError):
    """No room left in the person's storage for this file."""

    def __init__(self):
        super().__init__("Storage quota exceeded", 413)


def save_upload(user, stream, original_name, allow_files=False):
    """Validate and store an uploaded image or audio file from a binary stream. Returns the Image row.

    allow_files: also accept any other file (a PDF, document, archive...) as an attachment.
    """
    from ..thumbs import MIME_TYPES, measure, open_picture
    from ..uploads import ALLOWED_FORMATS, ATTACHED_FORMATS, AUDIO_TYPES, HEAD_BYTES, file_type, sound_in
    head = stream.read(HEAD_BYTES)
    stream.seek(0)
    audio_ext = sound_in(head, original_name, allow_files)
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
        formats = ATTACHED_FORMATS if allow_files else ALLOWED_FORMATS
        if fmt in formats:
            ext, mime = formats[fmt]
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
        raise QuotaFull()
    image_id = str(uuid.uuid4())
    filename = f"{image_id}.{ext}"
    folder = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename)
    write_upload(stream, path)
    picture = mime in MIME_TYPES
    dims = measure(path) if picture else None
    img = Image(
        id=image_id, user_id=user.id, filename=filename,
        original_name=os.path.basename(original_name or filename)[:255], mime_type=mime,
        size=os.path.getsize(path),
        width=dims[0] if dims else None, height=dims[1] if dims else None,
        ocr_status="pending" if (picture and current_app.config["OCR_ENABLED"]) else "skipped",
    )
    if user.storage_quota is not None:
        write_lock()  # others may have been stored since the first look, several at the same moment
        if user.storage_used + img.size > user.storage_quota:
            db.session.rollback()
            os.remove(path)
            raise QuotaFull()
    db.session.add(img)
    db.session.commit()
    if picture:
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
    from ..uploads import sniff_audio
    only_images = APIError("Only PNG, JPEG, GIF and WebP pictures can be uploaded here", 415)
    if sniff_audio(raw):
        raise only_images  # before it is stored: save_upload takes sound files
    try:
        return save_upload(user, io.BytesIO(raw), filename or "image")
    except APIError as e:
        raise only_images if e.status == 415 else e


# ---- reminders ---------------------------------------------------------------

def reminders_between(user, start, end, most=1):
    """[(note, [when its reminder rings between start and end])], soonest first. One that repeats rings several times: the
    first `most` of them, from its next one on (when it rang before isn't kept)."""
    from ..notes import mine_col, with_personal
    when, repeats = (mine_col(user, k) for k in ("reminder_at", "reminder_repeat"))  # a collaborator's are their own
    base = with_personal(accessible_query(user).filter(Note.deleted_at.is_(None)), user)
    notes = prefetch_notes(base.filter(when <= end, db.or_(when >= start, repeats.isnot(None))).all(), user)
    rows = [(n, rings(n.settings_for(user), start, end, most)) for n in notes]
    return sorted((r for r in rows if r[1]), key=lambda r: r[1][0])


def rings(mine, start, end, most):
    """When the reminder of mine (a Note or NoteCollaborator) rings from start to end: the first `most` times ahead."""
    times = [mine.reminder_at] if mine.reminder_at >= start else []
    rule, at = repeat.parse(mine.reminder_repeat), max(mine.reminder_at, start - timedelta(microseconds=1))
    while rule and len(times) < most and (at := repeat.next_time(rule, at)) <= end:
        times.append(at)
    return times


def written_between(user, start, end):
    """The notes that were created or edited in this time, last edited first."""
    found = accessible_query(user).filter(Note.deleted_at.is_(None), db.or_(
        Note.created_at.between(start, end), Note.edited_at.between(start, end)))
    return prefetch_notes(found.order_by(Note.edited_at.desc()).limit(1000).all(), user)


def trash_list(user):
    days = current_app.config["TRASH_RETENTION_DAYS"]
    notes = Note.query.filter(Note.user_id == user.id, Note.deleted_at.isnot(None), Note.purged.is_(False)) \
        .order_by(Note.deleted_at.desc()).all()
    return [(n, n.deleted_at + timedelta(days=days)) for n in notes]


__all__ = ["filter_notes", "is_locked", "search", "labels", "create", "edit", "trash", "restore", "iso"]
