"""Fast note lists: the same JSON as Note.to_dict(), built from plain column rows.

Building hundreds of Note objects through the ORM was most of the cost of a full sync (2,000 notes: about
110 of 124 ms). note_dicts() runs the caller's query for just the columns it needs and fills in owner names,
collaborator and comment counts and the viewer's permission with one query each.
"""
import json

from .extensions import db
from .models import Note, NoteCollaborator, NoteComment, User, iso

# Columns read for each note, in to_dict() order where it matters.
_COLS = (Note.id, Note.user_id, Note.archived, Note.color, Note.is_template, Note.locked, Note.encrypted,
         Note.ocr_text, Note.image_sizes_json, Note.created_by_app, Note.title, Note.content, Note.pinned,
         Note.tags_json, Note.folder, Note.reminder_at, Note.reminder_sent_at, Note.share_id, Note.purged,
         Note.created_at, Note.updated_at, Note.edited_at, Note.deleted_at)
_CHUNK = 500


def _loads(text, empty):
    if not text:
        return empty
    try:
        return json.loads(text)
    except ValueError:
        return empty


def _by_note(stmt_for_chunk, ids):
    out = {}
    for i in range(0, len(ids), _CHUNK):
        out.update(dict(db.session.execute(stmt_for_chunk(ids[i:i + _CHUNK])).all()))
    return out


def note_dicts(query, viewer):
    """Run a Note query (filters and order already applied) and return to_dict()-shaped dicts.

    viewer: the signed-in user, or None to report every note as "owner" (like to_dict() without a viewer).
    """
    rows = query.with_entities(*_COLS).all()
    if not rows:
        return []
    ids = [r.id for r in rows]
    counts = _by_note(lambda c: db.select(NoteCollaborator.note_id, db.func.count())
                      .where(NoteCollaborator.note_id.in_(c)).group_by(NoteCollaborator.note_id), ids)
    comments = _by_note(lambda c: db.select(NoteComment.note_id, db.func.count())
                        .where(NoteComment.note_id.in_(c), NoteComment.deleted_at.is_(None))
                        .group_by(NoteComment.note_id), ids)
    vid = viewer.id if viewer is not None else None
    shared = [r.id for r in rows if r.user_id != vid] if vid is not None else []
    # A collaborator sees their own pin, archive, colour, labels and reminder (see NoteCollaborator).
    mine = {}
    for i in range(0, len(shared), _CHUNK):
        for c in db.session.execute(db.select(
                NoteCollaborator.note_id, NoteCollaborator.permission, NoteCollaborator.pinned,
                NoteCollaborator.archived, NoteCollaborator.color, NoteCollaborator.tags_json,
                NoteCollaborator.reminder_at, NoteCollaborator.reminder_sent_at).where(
                NoteCollaborator.note_id.in_(shared[i:i + _CHUNK]), NoteCollaborator.user_id == vid)).all():
            mine[c.note_id] = c
    owner_ids = list({r.user_id for r in rows})
    names = dict(db.session.execute(db.select(User.id, db.func.coalesce(
        db.func.nullif(User.display_name, ""), User.username)).where(User.id.in_(owner_ids))).all())

    out = []
    for r in rows:
        if vid is None or r.user_id == vid:
            perm, p = "owner", r
        else:
            c = mine.get(r.id)
            perm, p = (c.permission, c) if c is not None else (None, r)
        out.append({
            "id": r.id,
            "owner_id": r.user_id,
            "owner_name": names.get(r.user_id),
            "permission": perm,
            "collaborator_count": counts.get(r.id, 0),
            "comment_count": comments.get(r.id, 0),
            "archived": p.archived,
            "color": p.color,
            "is_template": r.is_template,
            "locked": r.locked,
            "encrypted": r.encrypted,
            "ocr_text": r.ocr_text,
            "image_sizes": _loads(r.image_sizes_json, None),
            "created_by_app": r.created_by_app,
            "title": r.title,
            "content": r.content,
            "pinned": p.pinned,
            "tags": _loads(p.tags_json, []),
            "folder": r.folder,
            "reminder_at": iso(p.reminder_at),
            "reminder_sent": p.reminder_sent_at is not None,
            "share_id": r.share_id,
            "purged": r.purged,
            "created_at": iso(r.created_at),
            "updated_at": iso(r.updated_at),
            "edited_at": iso(r.edited_at or r.updated_at),
            "deleted": r.deleted_at is not None,
            "deleted_at": iso(r.deleted_at),
        })
    return out
