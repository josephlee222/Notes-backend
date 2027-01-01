"""Which uploads are in use, and the nightly clean-up of those that aren't.

A file is in use while its name stands anywhere in the database: in anyone's notes (Trash included) and their old
versions, in what is being typed live, a comment, a template on the marketplace, what a custom module keeps or somebody
shared in one. _texts() reads every column with text in it rather than a list of them, so that one added later counts as
well.

A file can be in no note for a while and still be wanted: cut from one note, and pasted into another on a phone that is
offline for three weeks. So a file nothing uses is only marked at first (images.orphaned_at). The mark goes when it is
used again, and the file is deleted once every nightly look for UNUSED_FILES_DAYS has found it unused. After a night
without one (the server was down, the clean-up was off, a backup was restored) the days are counted from the start.

What the server can't read counts as using anything: see _out_of_sight(). Any error ends the look with no file deleted.
"""
import logging
import re
from collections import defaultdict, namedtuple
from datetime import timedelta

from flask import current_app

from . import live
from .backups import last_planned
from .extensions import db, write_lock
from .models import (AccessRevocation, AppSetting, Image, ModuleData, ModuleGalleryItem, Note, NoteCollaborator,
                     NoteComment, NoteLiveDoc, NoteVersion, TemplateListing, iso, utcnow)
from .modules import enabled as modules_enabled
from .social import _in_notebook
from .utils import parse_dt

log = logging.getLogger(__name__)

# An upload's name is a UUID and an ending, and nothing else in a text looks like one. Without the first 8 characters: a
# search that starts with a fixed letter is six times as quick, and the other 24 tell files apart just as well.
ID = re.compile(r"-([0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
LAST_LOOK = "unused_files_look"
MISSED_AFTER = timedelta(hours=36)
File = namedtuple("File", "id filename size")


def ids_in(text):
    return {found.lower() for found in ID.findall(text or "")}


def _id_of(img):
    return next(iter(ids_in(img.filename)), None)


def delete_on(img):
    """When the clean-up deletes a file if it stays unused, or None if it doesn't."""
    days = current_app.config["UNUSED_FILES_DAYS"]
    return img.orphaned_at + timedelta(days=days) if img.orphaned_at and days > 0 else None


# ---- The nightly clean-up (slow worker) ------------------------------------------------------------------------------

def _texts(versions_after=0):
    """Every text in the database, apart from the uploads' own descriptions. versions_after: of the old versions only
    those with a higher id (they don't change once they are there)."""
    for table in db.metadata.sorted_tables:
        columns = [c for c in table.columns if isinstance(c.type, db.String)]
        if not columns or table is Image.__table__:
            continue
        rows = db.select(*columns)
        if table is NoteVersion.__table__:
            rows = rows.where(NoteVersion.id > versions_after)
        for row in db.session.execute(rows.execution_options(yield_per=500)):
            yield from filter(None, row)
    for session in NoteLiveDoc.query:
        doc, _ = live._build(session)
        live.doc_cache.drop(session.note_id)
        yield from live._read(doc)


def _used(versions_after=0):
    used = set()
    for text in _texts(versions_after):
        used |= ids_in(text)
    return used


def _out_of_sight():
    """The people whose files may be in a text the server can't read: everyone with a locked note (or a locked version of
    one), and everyone they share or shared a note with, because a file can be uploaded by one of them and be in a note
    that the other has locked since."""
    locked = {user_id for (user_id,) in (
        *db.session.query(Note.user_id).filter(Note.encrypted.isnot(None)).distinct(),
        *db.session.query(Note.user_id).join(NoteVersion).filter(NoteVersion.encrypted.isnot(None)).distinct())}
    pairs = [pair for shared in (NoteCollaborator, AccessRevocation) for pair in
             db.session.query(Note.user_id, shared.user_id).join(shared, shared.note_id == Note.id).distinct()]
    return locked | {b for a, b in pairs if a in locked} | {a for a, b in pairs if b in locked}


def _forget_marks():
    Image.query.filter(Image.orphaned_at.isnot(None)).update({"orphaned_at": None})
    AppSetting.query.filter_by(key=LAST_LOOK).delete()
    db.session.commit()


def clean_up(now=None):
    """Mark the files that nothing uses and delete those that have been marked for long enough. Runs once a night, after
    the backup. Returns how many were deleted, or None when it isn't time (or it is turned off)."""
    now = now or utcnow()
    days = current_app.config["UNUSED_FILES_DAYS"]
    row = db.session.get(AppSetting, LAST_LOOK)
    last = parse_dt(row.value) if row else None
    if days <= 0:
        if row:
            _forget_marks()
        return None
    if last and last_planned(now) <= last <= now:
        return None
    count_on = last is not None and timedelta(0) <= now - last <= MISSED_AFTER

    newest_version = db.session.query(db.func.max(NoteVersion.id)).scalar() or 0
    used = _used()
    write_lock()  # from here on nobody can save anything
    hidden = _out_of_sight()
    files = Image.query.options(db.defer(Image.ocr_text)).all()
    due, unused, kept = [], 0, 0
    for img in files:
        if img.user_id in hidden or _id_of(img) is None or _id_of(img) in used:
            img.orphaned_at = None
            kept += img.user_id in hidden
            continue
        unused += 1
        if img.orphaned_at is None or not count_on:
            img.orphaned_at = now
        elif delete_on(img) <= now:
            due.append(img)
    if due:
        # Somebody may have put one back since they were read.
        used = _used(versions_after=newest_version)
        due = [img for img in due if _id_of(img) not in used]
    gone = [File(img.id, img.filename, img.size or 0) for img in due]
    for img in due:
        db.session.delete(img)
    db.session.merge(AppSetting(key=LAST_LOOK, value=iso(now)))
    db.session.commit()

    from .uploads import remove_files
    remove_files(gone)
    log.info("Unused files: %d of %d uploads are used nowhere, %d of them deleted (%.1f MB). %d were left alone, because "
             "the server can't read all notes they may be in", unused, len(files), len(gone),
             sum(f.size for f in gone) / 1e6, kept)
    return len(gone)


# ---- Where a person's files are used (the Storage page) --------------------------------------------------------------

def _seen_by_others(user):
    """The ids of the person's notes that others can open: shared with someone, by link or in a public notebook."""
    mine = db.session.query(Note.id).filter(Note.user_id == user.id)
    found = [mine.join(NoteCollaborator), mine.filter(Note.share_id.isnot(None))]
    if modules_enabled(user, "notebooks"):
        found += [_in_notebook(nb).with_entities(Note.id) for nb in user.notebooks]
    return {note_id for notes in found for (note_id,) in notes}


def where_used(user, files):
    """{upload id: [place]} for these files of the person's. A place is one of
      {"type": "note", "id", "title", "trashed", "shared"}
                                                     in this note; "comment": in a comment on it; "history": only old
                                                     versions of it still have the file, and nothing else does.
                                                     shared: other people can open the note too
      {"type": "template", "id", "title", "mine"}    in a template on the marketplace
      {"type": "module", "id"}                       in what this custom module keeps for the person, or in its gallery
      {"type": "other"}                              in something of somebody else's that this person can't open
    Locked notes aren't in it: only the person's own devices can read them."""
    ids = {_id_of(f): f.id for f in files}
    places = defaultdict(list)

    def add(text, place):
        for file_id in map(ids.get, ids_in(text) & ids.keys()):
            if place not in places[file_id]:
                places[file_id].append(place)

    shared_with_me = db.session.query(NoteCollaborator.note_id).filter_by(user_id=user.id)
    theirs = {note_id for (note_id,) in shared_with_me}
    seen_by_others = theirs | _seen_by_others(user)
    notes = {}  # the ones this person can open, as a place
    for n in db.session.query(Note.id, Note.user_id, Note.title, Note.deleted_at, Note.content).filter(
            Note.purged.is_(False), Note.encrypted.is_(None)):
        trashed = n.deleted_at is not None
        if n.user_id == user.id or (n.id in theirs and not trashed):
            notes[n.id] = {"id": n.id, "title": n.title, "trashed": trashed,
                           "shared": n.id in seen_by_others and not trashed}
        add(n.content, _in_note("note", notes.get(n.id)))
    for note_id, body in db.session.query(NoteComment.note_id, NoteComment.body).filter(NoteComment.deleted_at.is_(None)):
        add(body, _in_note("comment", notes.get(note_id)))
    for t in db.session.query(TemplateListing.id, TemplateListing.author_id, TemplateListing.title, TemplateListing.hidden,
                              TemplateListing.description, TemplateListing.content):
        mine = t.author_id == user.id
        place = {"type": "template", "id": t.id, "title": t.title, "mine": mine}
        add(f"{t.description}\n{t.content}", place if mine or not t.hidden else OTHER)
    for d in db.session.query(ModuleData.user_id, ModuleData.module_id, ModuleData.value_json):
        add(d.value_json, {"type": "module", "id": d.module_id} if d.user_id == user.id else OTHER)
    for g in db.session.query(ModuleGalleryItem.author_id, ModuleGalleryItem.module_id, ModuleGalleryItem.hidden,
                              ModuleGalleryItem.description, ModuleGalleryItem.card_json,
                              ModuleGalleryItem.content_json).yield_per(100):
        seen = g.author_id == user.id or not g.hidden
        add(f"{g.description}\n{g.card_json}\n{g.content_json}", {"type": "module", "id": g.module_id} if seen else OTHER)
    left = ids.keys() - {_id_of(f) for f in files if places[f.id]}
    old = db.session.query(NoteVersion.note_id, NoteVersion.content).join(Note).filter(
        NoteVersion.encrypted.is_(None), db.or_(Note.user_id == user.id, Note.id.in_(shared_with_me)))
    for note_id, text in old.yield_per(500) if left else ():
        found = ids_in(text) & left
        if found and note_id in notes:
            place = _in_note("history", notes[note_id])
            for file_id in map(ids.get, found):
                if place not in places[file_id]:
                    places[file_id].append(place)
    return places


OTHER = {"type": "other"}


def _in_note(kind, note):
    return {"type": kind, **note} if note else OTHER
