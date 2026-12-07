import json
import secrets
import uuid
from datetime import datetime, timezone

from flask import g, has_request_context
from werkzeug.security import check_password_hash, generate_password_hash

from .extensions import db


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt):
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def new_id():
    return str(uuid.uuid4())


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    display_name = db.Column(db.String(120))
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    # Bytes; NULL means unlimited.
    storage_quota = db.Column(db.BigInteger, nullable=True)
    # Opaque client-side lock config (e.g. PBKDF2 PIN hash), stored as JSON text.
    lock_json = db.Column("lock", db.Text, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    push_subscriptions = db.relationship(
        "PushSubscription", backref="user", cascade="all, delete-orphan", lazy="dynamic"
    )
    notes = db.relationship("Note", backref="user", cascade="all, delete-orphan", lazy="dynamic")
    images = db.relationship("Image", backref="user", cascade="all, delete-orphan", lazy="dynamic")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def storage_used(self):
        return db.session.query(db.func.coalesce(db.func.sum(Image.size), 0)).filter(
            Image.user_id == self.id
        ).scalar()

    def to_dict(self, with_stats=False):
        d = {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "is_admin": self.is_admin,
            "is_active": self.is_active,
            "created_at": iso(self.created_at),
            "updated_at": iso(self.updated_at),
            "storage_used": self.storage_used,
            "storage_quota": self.storage_quota,
            "last_seen_at": iso(self.last_seen_at),
        }
        if with_stats:
            d["note_count"] = self.notes.filter(Note.deleted_at.is_(None)).count()
            d["storage_quota_mb"] = (
                None if self.storage_quota is None else round(self.storage_quota / (1024 * 1024), 2)
            )
        return d


class Note(db.Model):
    __tablename__ = "notes"

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False, default="")
    content = db.Column(db.Text, nullable=False, default="")
    pinned = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    # Server-side time of the last write; used for ?since= sync queries.
    synced_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    tags_json = db.Column("tags", db.Text, nullable=False, default="[]")
    folder = db.Column(db.String(120), nullable=True, index=True)
    reminder_at = db.Column(db.DateTime, nullable=True, index=True)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    share_id = db.Column(db.String(64), nullable=True, unique=True, index=True)
    purged = db.Column(db.Boolean, nullable=False, default=False)
    archived = db.Column(db.Boolean, nullable=False, default=False)
    color = db.Column(db.String(32), nullable=True)
    is_template = db.Column(db.Boolean, nullable=False, default=False)
    locked = db.Column(db.Boolean, nullable=False, default=False)

    collaborators = db.relationship(
        "NoteCollaborator", backref="note", cascade="all, delete-orphan", lazy="dynamic"
    )

    def permission_for(self, user):
        if user is None:
            return None
        if self.user_id == user.id:
            return "owner"
        c = self.collaborators.filter_by(user_id=user.id).first()
        return c.permission if c else None

    versions = db.relationship(
        "NoteVersion", backref="note", cascade="all, delete-orphan", lazy="dynamic",
        order_by="NoteVersion.created_at.desc()",
    )

    @property
    def tags(self):
        try:
            return json.loads(self.tags_json or "[]")
        except ValueError:
            return []

    @tags.setter
    def tags(self, value):
        self.tags_json = json.dumps(value or [])

    def to_dict(self, viewer=None):
        if viewer is None and has_request_context():
            viewer = g.get("user")
        owner = self.user
        return {
            "id": self.id,
            "owner_id": self.user_id,
            "owner_name": (owner.display_name or owner.username) if owner else None,
            "permission": self.permission_for(viewer) if viewer else "owner",
            "collaborator_count": self.collaborators.count(),
            "archived": self.archived,
            "color": self.color,
            "is_template": self.is_template,
            "locked": self.locked,
            "title": self.title,
            "content": self.content,
            "pinned": self.pinned,
            "tags": self.tags,
            "folder": self.folder,
            "reminder_at": iso(self.reminder_at),
            "reminder_sent": self.reminder_sent_at is not None,
            "share_id": self.share_id,
            "purged": self.purged,
            "created_at": iso(self.created_at),
            "updated_at": iso(self.updated_at),
            "deleted": self.deleted_at is not None,
            "deleted_at": iso(self.deleted_at),
        }


class Image(db.Model):
    __tablename__ = "images"

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False, unique=True)
    original_name = db.Column(db.String(255))
    mime_type = db.Column(db.String(64))
    size = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


def new_share_id():
    return secrets.token_urlsafe(12)


class NoteVersion(db.Model):
    __tablename__ = "note_versions"

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False, default="")
    content = db.Column(db.Text, nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "content": self.content,
            "created_at": iso(self.created_at),
            "size": len(self.content or ""),
        }


class PushSubscription(db.Model):
    __tablename__ = "push_subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def info(self):
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


class NoteCollaborator(db.Model):
    __tablename__ = "note_collaborators"
    __table_args__ = (db.UniqueConstraint("note_id", "user_id", name="uq_note_collaborator"),)

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    permission = db.Column(db.String(8), nullable=False, default="edit")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User", backref=db.backref("collaborations", cascade="all, delete-orphan", lazy="dynamic"))

    def to_dict(self):
        return {
            "user_id": self.user_id,
            "username": self.user.username,
            "display_name": self.user.display_name,
            "permission": self.permission,
            "created_at": iso(self.created_at),
        }


class AccessRevocation(db.Model):
    """Records that a user lost access to a shared note, so their ?since sync can drop it."""
    __tablename__ = "access_revocations"

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


class NotePresence(db.Model):
    __tablename__ = "note_presence"

    note_id = db.Column(db.String(36), db.ForeignKey("notes.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    last_seen = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
