"""Deleting an account, the same way whether the person asks for it or an admin does it."""
import logging
import os

from flask import current_app

from .extensions import db, write_lock
from .models import AccessRevocation, Image, Note, NoteCollaborator, utcnow
from .thumbs import remove_all
from .utils import KNOWN, clear_attempts

log = logging.getLogger(__name__)


def delete_account(user):
    """Delete the account and everything in it. The people its notes were shared with are told that they lost access,
    or the notes would stay on their devices. The files go last: if the account can't be deleted, they are still there."""
    username = user.username
    files = db.session.query(Image.id, Image.filename).filter(Image.user_id == user.id).all()
    write_lock()
    now = utcnow()
    for c in NoteCollaborator.query.join(Note).filter(Note.user_id == user.id).all():
        db.session.add(AccessRevocation(note_id=c.note_id, user_id=c.user_id, created_at=now))
    db.session.delete(user)
    db.session.commit()
    clear_attempts(KNOWN, username)
    for f in files:
        path = os.path.join(current_app.config["UPLOAD_FOLDER"], f.filename)
        try:
            if os.path.exists(path):
                os.remove(path)
            remove_all(f)
        except OSError:  # nothing in the database names it any more, so the log has to
            log.exception("A file of a deleted account could not be removed: %s", f.filename)
