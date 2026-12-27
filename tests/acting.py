"""What AI apps and custom modules do for a person through app/services/notes.py: nothing on the web API does it."""
from app.extensions import db
from app.models import Note, User
from app.services import notes as svc


def as_person(client, h, fn):
    """fn(user), for the person of these headers."""
    uid = client.get("/api/auth/me", headers=h).get_json()["id"]
    with client.application.app_context():
        return fn(db.session.get(User, uid))


def rename_label(client, h, old, new):
    return as_person(client, h, lambda user: svc.rename_label(user, old, new))


def restore_version(client, h, note_id, version_id):
    """The note, as the API gives it."""
    return as_person(client, h, lambda user: svc.restore_version(user, db.session.get(Note, note_id), version_id).to_dict(viewer=user))
