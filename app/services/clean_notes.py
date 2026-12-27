"""Runs clean_text.clean() over every stored note: `flask clean-text` and POST /api/admin/clean-text.

It isn't an edit by anyone: people keep seeing when they last changed a note, nobody is told about it, and History has the
text from before. updated_at moves, so every device fetches the new text; an edit made there meanwhile is merged with
it like with any other change (merge.py knows the codes).
"""
import logging
import time
from datetime import timedelta

from ..extensions import db, write_lock
from ..models import Note, NoteLiveClient, NotePresence, TemplateListing, utcnow
from .clean_text import clean, codes_in

log = logging.getLogger(__name__)

SOURCE = "Clean-up"  # what History calls the reason for the version from before
IN_USE = timedelta(minutes=5)  # a note someone changed or had open since then waits for the next run
READ, WRITE = 50, 20  # notes at a time
PAUSE = 0.05  # seconds between two writes, for everybody else's


def run(apply=False, seconds=None):
    """Counts the notes (and marketplace templates) with codes that can go, and takes them out with apply=True. Returns
    numbers only. seconds: stop after so many; "more" says whether there was more to do then."""
    end = time.monotonic() + seconds if seconds else None
    found = {"notes": 0, "codes": 0, "changed": 0, "more": False, "skipped": {
        "locked": _count(Note.purged.is_(False), db.or_(Note.locked.is_(True), Note.encrypted.isnot(None))),
        "in_use": 0, "erased": _count(Note.purged.is_(True)), "failed": 0}}
    for model in (Note, TemplateListing):
        texts = db.session.query(model.id, model.content).filter(_may_have_codes(model.content))
        if model is Note:
            texts = texts.filter(Note.purged.is_(False), Note.locked.is_(False), Note.encrypted.is_(None))
        last = ""
        while rows := texts.filter(model.id > last).order_by(model.id).limit(READ).all():
            db.session.commit()  # (nothing stays open while the texts are worked on)
            last = rows[-1].id
            todo = {}
            for note_id, old in rows:
                try:
                    new = clean(old)
                except Exception:  # one odd note doesn't keep all others waiting
                    log.exception("clean-up of %s left as it is", note_id)
                    found["skipped"]["failed"] += 1
                    continue
                if new != old:
                    todo[note_id] = old, new
                    found["codes"] += codes_in(old) - codes_in(new)
            found["notes"] += len(todo)
            if model is Note:
                used = _in_use(todo)
                found["skipped"]["in_use"] += len(used)
                todo = {k: v for k, v in todo.items() if k not in used}
            for ids in [list(todo)[i:i + WRITE] for i in range(0, len(todo), WRITE)] if apply else []:
                found["changed"] += _write(model, {k: todo[k] for k in ids})
                time.sleep(PAUSE)
            if end and time.monotonic() > end:
                found["more"] = True
                break
        if found["more"]:
            break
    if apply:
        log.info("clean-up of stored notes: %s", found)
    return found


def _count(*which):
    return db.session.query(db.func.count(Note.id)).filter(*which).scalar()


def _may_have_codes(content):
    return db.or_(content.contains("&#x"), content.contains("\\\n", autoescape=True), content.contains("\\\r", autoescape=True),
                  content.endswith("\\", autoescape=True))


def _in_use(ids):
    since = utcnow() - IN_USE
    return {found for column, at in ((Note.id, Note.updated_at), (NotePresence.note_id, NotePresence.last_seen),
                                     (NoteLiveClient.note_id, NoteLiveClient.seen_at))
            for found, in db.session.query(column).filter(column.in_(ids), at > since)} if ids else set()


def _write(model, texts):
    """Puts the new texts in place: {id: (the old one, the new one)}. Returns how many; one that was changed since it was
    read is left for the next run."""
    from ..live import forget
    from ..notes import snapshot

    write_lock()
    now = utcnow()
    used = _in_use(texts) if model is Note else ()
    changed = 0
    for row in model.query.filter(model.id.in_(texts)).populate_existing():
        old, new = texts[row.id]
        if row.content != old or row.id in used:
            continue
        values = {"content": new}
        if model is Note:
            snapshot(row, now, force=True, source=SOURCE)
            values |= {"updated_at": max(now, row.updated_at), "synced_at": now}
            # Someone's open editor that is offline has rewritten the same words in the live document. Both changes there
            # would double them; when that editor finds a new document, it merges the texts, which knows the codes.
            forget(row.id)
        # (Not through the model: what listens there tells people and other apps about an edit.)
        db.session.execute(db.update(model).where(model.id == row.id).values(**values).execution_options(synchronize_session=False))
        db.session.expire(row)
        changed += 1
    db.session.commit()
    return changed
