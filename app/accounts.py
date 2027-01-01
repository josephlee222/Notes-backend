"""Deleting an account, the same way whether the person asks for it or an admin does it."""
from .extensions import db, write_lock
from .models import AccessRevocation, Image, Note, NoteCollaborator, utcnow
from .modules.custom import asked
from .uploads import remove_files
from .utils import KNOWN, clear_attempts


def delete_account(user):
    """Delete the account and everything in it. The people its notes were shared with are told that they lost access,
    or the notes would stay on their devices. The files go last: if the account can't be deleted, they are still there."""
    username = user.username
    files = db.session.query(Image.id, Image.filename).filter(Image.user_id == user.id).all()
    write_lock()
    waiting = asked.waiting_ids(user_id=user.id)
    now = utcnow()
    for c in NoteCollaborator.query.join(Note).filter(Note.user_id == user.id).all():
        db.session.add(AccessRevocation(note_id=c.note_id, user_id=c.user_id, created_at=now))
    db.session.delete(user)
    db.session.commit()
    clear_attempts(KNOWN, username)
    remove_files(files)
    asked.drop_zips(waiting)
