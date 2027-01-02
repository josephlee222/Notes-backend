import functools
import json
import secrets
import threading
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


def tags_text(tags):
    """How a list of labels is stored: every letter as it is written (仕事, not \\u4ed5\\u4e8b), so that the database
    can compare and search labels in every language."""
    return json.dumps(tags or [], ensure_ascii=False)


# Checking a password takes 32 MB of memory for a moment (scrypt), so a burst of sign-ins is worked off a few at a time.
_hashing = threading.BoundedSemaphore(4)


def _password_matches(password_hash, password):
    with _hashing:
        return check_password_hash(password_hash, password)


@functools.cache
def _nobodys_hash():
    return generate_password_hash(secrets.token_urlsafe())


def check_missing_user(password):
    """Always False, after as much work as User.check_password."""
    return _password_matches(_nobodys_hash(), password) and False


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
    # JSON list of locks that were removed, newest first (app/locked.py).
    old_locks_json = db.Column("old_locks", db.Text, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    # Bumped on password change / "sign out everywhere"; tokens carry it and older ones are rejected.
    token_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    # Interactive cards in AI apps that can show them (app/mcp_views.py); on unless the user turns them off.
    mcp_views_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    @property
    def mcp_enabled(self):
        """ "Allow AI apps": whether the AI apps module is on for this user (app/modules/__init__.py, id "ai")."""
        from .modules import enabled_by_id
        return enabled_by_id(self.id, "ai")

    @mcp_enabled.setter
    def mcp_enabled(self, on):
        """Record the user's own AI apps choice (the admin's policy still decides when it is off or always on).
        The caller commits."""
        row = db.session.get(UserModule, (self.id, "ai"))
        if row is None:
            db.session.add(UserModule(user_id=self.id, module_id="ai", enabled=bool(on), updated_at=utcnow()))
        else:
            row.enabled, row.updated_at = bool(on), utcnow()

    # JSON {pinned, colors, sort, extra}: label preferences synced across devices (app/label_prefs.py).
    label_prefs = db.Column(db.Text, nullable=True)
    # JSON {at, look}: what the web app looks like, synced across devices (app/appearance.py).
    appearance = db.Column(db.Text, nullable=True)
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
        return _password_matches(self.password_hash, password)

    @property
    def storage_used(self):
        if getattr(self, "_storage_used", None) is not None:
            return self._storage_used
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
            "mcp_enabled": bool(self.mcp_enabled),
        }
        if with_stats:
            d["note_count"] = self.notes.filter(Note.deleted_at.is_(None)).count()
            d["storage_quota_mb"] = (
                None if self.storage_quota is None else round(self.storage_quota / (1024 * 1024), 2)
            )
        return d


class Note(db.Model):
    __tablename__ = "notes"
    __table_args__ = (
        db.Index("ix_notes_user_synced", "user_id", "synced_at"),    # sync: GET /api/notes?since=
        db.Index("ix_notes_user_edited", "user_id", "edited_at"),    # lists, newest first
    )

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False, default="")
    content = db.Column(db.Text, nullable=False, default="")
    pinned = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # The note's version: moves on when the text or a setting of the owner changes, a new pin or label included (sharing
    # and comments only move synced_at). People see edited_at.
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    # When its title or text was last written in: what lists sort by and show.
    edited_at = db.Column(db.DateTime, nullable=True, default=utcnow)
    # When the colour or the reminder was last changed (the owner's; see NoteCollaborator.settings_at).
    settings_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    # Server-side time of the last write; used for ?since= sync queries.
    synced_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    tags_json = db.Column("tags", db.Text, nullable=False, default="[]")
    folder = db.Column(db.String(120), nullable=True, index=True)
    reminder_at = db.Column(db.DateTime, nullable=True, index=True)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    reminder_repeat = db.Column(db.String(160), nullable=True)  # the rule a repeating one goes by (app/repeat.py)
    share_id = db.Column(db.String(64), nullable=True, unique=True, index=True)
    purged = db.Column(db.Boolean, nullable=False, default=False)
    archived = db.Column(db.Boolean, nullable=False, default=False)
    color = db.Column(db.String(32), nullable=True)
    is_template = db.Column(db.Boolean, nullable=False, default=False)
    locked = db.Column(db.Boolean, nullable=False, default=False)
    # Opaque client-side ciphertext (e.g. AES-GCM JSON). When set, title/content are empty.
    encrypted = db.Column(db.Text, nullable=True)
    # Text extracted from images the note embeds (for search).
    ocr_text = db.Column(db.Text, nullable=True)
    # {"<upload filename>": [width, height]} for the uploaded images the note embeds, so apps can reserve
    # each picture's space before it loads. Kept up to date with ocr_text (see notes.refresh_ocr_text).
    image_sizes_json = db.Column("image_sizes", db.Text, nullable=True)
    # Name of the AI app (MCP grant / access token) that created the note; set once, never changed.
    created_by_app = db.Column(db.String(255), nullable=True)
    # The last saves that named their base (JSON list of short hashes, see notes._merge_base).
    saves_json = db.Column("saves", db.Text, nullable=True)

    collaborators = db.relationship(
        "NoteCollaborator", backref="note", cascade="all, delete-orphan", lazy="dynamic"
    )
    comments = db.relationship("NoteComment", backref="note", cascade="all, delete-orphan", lazy="dynamic")

    def permission_for(self, user):
        if user is None:
            return None
        if self.user_id == user.id:
            return "owner"
        pre = getattr(self, "_pre", None)
        if pre is not None and pre.get("viewer_id") == user.id:
            return pre["perm"]
        c = self.collaborators.filter_by(user_id=user.id).first()
        return c.permission if c else None

    def settings_for(self, user):
        """Where `user`'s pin, archive, colour, labels and reminder for this note live: the note itself for
        its owner, their NoteCollaborator row for a collaborator, None for anyone else."""
        if user is None:
            return None
        if self.user_id == user.id:
            return self
        pre = getattr(self, "_pre", None)
        if pre is not None and pre.get("viewer_id") == user.id and "mine" in pre:
            return pre["mine"]
        return self.collaborators.filter_by(user_id=user.id).first()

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
        self.tags_json = tags_text(value)

    @property
    def image_sizes(self):
        if not self.image_sizes_json:
            return None
        try:
            return json.loads(self.image_sizes_json)
        except ValueError:
            return None

    def to_dict(self, viewer=None):
        if viewer is None and has_request_context():
            viewer = g.get("user")
        owner = self.user
        mine = (self.settings_for(viewer) if viewer else None) or self
        return {
            "id": self.id,
            "owner_id": self.user_id,
            "owner_name": (owner.display_name or owner.username) if owner else None,
            "permission": self.permission_for(viewer) if viewer else "owner",
            "collaborator_count": (self._pre["count"] if getattr(self, "_pre", None) is not None
                                   else self.collaborators.count()),
            **comment_fields(self._pre["comments"] if getattr(self, "_pre", None) is not None
                             else comment_counts([self.id]).get(self.id)),
            "archived": mine.archived,
            "color": mine.color,
            "is_template": self.is_template,
            "locked": self.locked,
            "encrypted": self.encrypted,
            "ocr_text": self.ocr_text,
            "image_sizes": self.image_sizes,
            "created_by_app": self.created_by_app,
            "title": self.title,
            "content": self.content,
            "pinned": mine.pinned,
            "tags": mine.tags,
            "folder": self.folder,
            "reminder_at": iso(mine.reminder_at),
            "reminder_repeat": mine.reminder_repeat,
            "reminder_sent": mine.reminder_sent_at is not None,
            "share_id": self.share_id,
            "purged": self.purged,
            "created_at": iso(self.created_at),
            "updated_at": iso(self.updated_at),
            "edited_at": iso(self.edited_at or self.updated_at),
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
    # pending | done | failed | skipped
    ocr_status = db.Column(db.String(16), nullable=False, default="skipped", server_default="skipped", index=True)
    ocr_text = db.Column(db.Text, nullable=True)
    # Pixel size as displayed (after EXIF rotation). None: not measured yet; 0 x 0: not a readable image.
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    # When the nightly look at which files are used first found that nothing uses this one (app/file_uses.py).
    orphaned_at = db.Column(db.DateTime, nullable=True)


def new_share_id():
    return secrets.token_urlsafe(12)


class NoteVersion(db.Model):
    __tablename__ = "note_versions"
    __table_args__ = (db.Index("ix_note_versions_note_created", "note_id", "created_at"),)

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False, default="")
    content = db.Column(db.Text, nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # Set when the version was saved just before an AI app (MCP) edited the note: the app's name.
    source = db.Column(db.String(120), nullable=True)
    # A version of a locked note: its ciphertext, with no title and content.
    encrypted = db.Column(db.Text, nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "content": self.content,
            "encrypted": self.encrypted,
            "created_at": iso(self.created_at),
            "size": len(self.encrypted or self.content or ""),
            "source": self.source,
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
    __table_args__ = (db.UniqueConstraint("note_id", "user_id", name="uq_note_collaborator"),
                      db.Index("ix_note_collaborators_user_settings", "user_id", "settings_at"))

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    permission = db.Column(db.String(8), nullable=False, default="edit")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # This collaborator's own way of organising the note (PERSONAL_FIELDS). The owner's live on the note.
    pinned = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    archived = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    color = db.Column(db.String(32), nullable=True)
    tags_json = db.Column("tags", db.Text, nullable=False, default="[]", server_default="[]")
    reminder_at = db.Column(db.DateTime, nullable=True, index=True)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    reminder_repeat = db.Column(db.String(160), nullable=True)  # the rule a repeating one goes by (app/repeat.py)
    # When these last changed, so the collaborator's ?since sync picks the note up again.
    settings_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("collaborations", cascade="all, delete-orphan", lazy="dynamic"))

    @property
    def tags(self):
        try:
            return json.loads(self.tags_json or "[]")
        except ValueError:
            return []

    @tags.setter
    def tags(self, value):
        self.tags_json = tags_text(value)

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


class NoteLiveDoc(db.Model):
    """Shared Yjs document for live editing of a note: a compacted snapshot plus the updates after it."""
    __tablename__ = "note_live_docs"

    note_id = db.Column(db.String(36), db.ForeignKey("notes.id", ondelete="CASCADE"), primary_key=True)
    state = db.Column(db.LargeBinary, nullable=False)
    # Highest NoteLiveUpdate.id already folded into `state`.
    state_seq = db.Column(db.Integer, nullable=False, default=0)
    # Hash of the title/content last copied between the document and the note row.
    synced_hash = db.Column(db.String(64), nullable=False, default="")
    synced_title = db.Column(db.Text, nullable=True)
    synced_content = db.Column(db.Text, nullable=True)
    # Changes when the session starts over; editors holding an older one reload the document.
    session = db.Column(db.String(32), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class NoteLiveUpdate(db.Model):
    __tablename__ = "note_live_updates"
    __table_args__ = (db.Index("ix_note_live_updates_note_id_id", "note_id", "id"), {"sqlite_autoincrement": True})

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id", ondelete="CASCADE"), nullable=False)
    client_id = db.Column(db.String(64), nullable=False)
    user_id = db.Column(db.Integer, nullable=True)
    data = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class NoteLiveClient(db.Model):
    """One open editor (a browser tab) in a live session, with its cursor."""
    __tablename__ = "note_live_clients"

    note_id = db.Column(db.String(36), db.ForeignKey("notes.id", ondelete="CASCADE"), primary_key=True)
    client_id = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    cursor = db.Column(db.Text, nullable=True)
    seen_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


TEMPLATE_CATEGORIES = ("work", "personal", "study", "planning", "other")


class TemplateListing(db.Model):
    __tablename__ = "template_listings"

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source_note_id = db.Column(db.String(36), nullable=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    content = db.Column(db.Text, nullable=False, default="")
    tags_json = db.Column("tags", db.Text, nullable=False, default="[]")
    color = db.Column(db.String(32), nullable=True)
    category = db.Column(db.String(32), nullable=False, default="other", index=True)
    installs = db.Column(db.Integer, nullable=False, default=0)
    hidden = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    author = db.relationship("User", backref=db.backref("templates", cascade="all, delete-orphan", lazy="dynamic"))
    reports = db.relationship("TemplateReport", backref="listing", cascade="all, delete-orphan", lazy="dynamic")

    @property
    def tags(self):
        try:
            return json.loads(self.tags_json or "[]")
        except ValueError:
            return []

    @tags.setter
    def tags(self, value):
        self.tags_json = tags_text(value)

    def to_dict(self, viewer=None, admin=False):
        if viewer is None and has_request_context():
            viewer = g.get("user")
        d = {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "content": self.content,
            "tags": self.tags,
            "color": self.color,
            "category": self.category,
            "author_id": self.author_id,
            "author_name": (self.author.display_name or self.author.username) if self.author else None,
            "installs": self.installs,
            "created_at": iso(self.created_at),
            "published_at": iso(self.created_at),
            "updated_at": iso(self.updated_at),
            "mine": bool(viewer and viewer.id == self.author_id),
            "hidden": self.hidden,
        }
        if admin:
            d["report_count"] = self.reports.count()
            d["reports"] = [r.to_dict() for r in self.reports.order_by(TemplateReport.created_at.desc()).limit(20)]
        return d


class TemplateReport(db.Model):
    __tablename__ = "template_reports"

    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(db.String(36), db.ForeignKey("template_listings.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    reason = db.Column(db.String(500), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def to_dict(self):
        return {"user_id": self.user_id, "reason": self.reason, "created_at": iso(self.created_at)}


class BackupRun(db.Model):
    __tablename__ = "backup_runs"

    id = db.Column(db.Integer, primary_key=True)
    # queued | running | success | failed
    status = db.Column(db.String(16), nullable=False, default="queued", index=True)
    trigger = db.Column(db.String(16), nullable=False, default="schedule")
    destination = db.Column(db.String(255), nullable=True)
    location = db.Column(db.String(500), nullable=True)
    size = db.Column(db.BigInteger, nullable=True)
    error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        return {
            "id": self.id, "at": iso(self.finished_at or self.created_at), "status": self.status,
            "trigger": self.trigger, "destination": self.destination, "location": self.location,
            "size": self.size, "error": self.error, "created_at": iso(self.created_at),
            "finished_at": iso(self.finished_at),
        }


class AuthAttempt(db.Model):
    """Failed logins, sign-ups and other counted calls, used for rate limiting across all workers; and the addresses
    each account has signed in from (kind "known", app/utils.py)."""
    __tablename__ = "auth_attempts"

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(16), nullable=False)  # login | register | password | known | ...
    ip = db.Column(db.String(64), nullable=False, index=True)
    username = db.Column(db.String(64), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


def prefetch_notes(notes, viewer):
    """Load collaborator counts and the viewer's permissions for many notes in two queries,
    so Note.to_dict() does not query per note."""
    if not notes:
        return notes
    ids = [n.id for n in notes]
    counts, mine = {}, {}
    for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
        counts.update(dict(db.session.query(NoteCollaborator.note_id, db.func.count())
                           .filter(NoteCollaborator.note_id.in_(chunk)).group_by(NoteCollaborator.note_id).all()))
        if viewer is not None:
            mine.update({c.note_id: c for c in NoteCollaborator.query.filter(
                NoteCollaborator.note_id.in_(chunk), NoteCollaborator.user_id == viewer.id)})
    owner_ids = {n.user_id for n in notes}
    if owner_ids:
        User.query.filter(User.id.in_(owner_ids)).all()  # warm the identity map for n.user
    comments = comment_counts(ids)
    for n in notes:
        c = mine.get(n.id)
        n._pre = {"count": counts.get(n.id, 0), "perm": c.permission if c else None, "comments": comments.get(n.id),
                  "viewer_id": viewer.id if viewer is not None else None, "mine": c}
    return notes


def comment_counts(ids):
    """{note id: (comments still open, those and the resolved ones)}, for the notes that have any."""
    out = {}
    for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
        for note_id, still_open, total in db.session.query(
                NoteComment.note_id, db.func.sum(db.case((NoteComment.resolved, 0), else_=1)), db.func.count()).filter(
                NoteComment.note_id.in_(chunk), NoteComment.deleted_at.is_(None)).group_by(NoteComment.note_id):
            out[note_id] = still_open, total
    return out


def comment_fields(counts):
    """What a note's dict says about its comments. comment_count is what people see as a number: resolved ones are done
    with. comment_total tells whether there is anything to look at at all."""
    still_open, total = counts or (0, 0)
    return {"comment_count": still_open, "comment_total": total}


class NoteComment(db.Model):
    __tablename__ = "note_comments"

    id = db.Column(db.Integer, primary_key=True)
    note_id = db.Column(db.String(36), db.ForeignKey("notes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    anchor = db.Column(db.String(500), nullable=True)
    resolved = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)  # tombstone so ?since can report deletions

    author = db.relationship("User", backref=db.backref("comments", cascade="all, delete-orphan", lazy="dynamic"))

    def to_dict(self, viewer=None, perm=None):
        mine = bool(viewer and viewer.id == self.user_id)
        return {
            "id": self.id, "note_id": self.note_id, "user_id": self.user_id,
            "username": self.author.username if self.author else None,
            "display_name": (self.author.display_name or self.author.username) if self.author else None,
            "body": "" if self.deleted_at else self.body, "anchor": None if self.deleted_at else self.anchor,
            "resolved": self.resolved, "deleted": self.deleted_at is not None,
            "created_at": iso(self.created_at), "updated_at": iso(self.updated_at),
            "mine": mine, "can_edit": mine, "can_delete": mine or perm == "owner",
            "can_resolve": perm in ("owner", "edit"),
        }


class Notebook(db.Model):
    """A label published as a read-only public site."""
    __tablename__ = "notebooks"
    __table_args__ = (db.UniqueConstraint("user_id", "slug", name="uq_notebook_slug"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    label = db.Column(db.String(255), nullable=False)
    slug = db.Column(db.String(80), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    published_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    owner = db.relationship("User", backref=db.backref("notebooks", cascade="all, delete-orphan", lazy="dynamic"))


# ---- MCP: OAuth clients, grants, tokens, audit -------------------------------

class AppSetting(db.Model):
    """Small runtime key/value settings an admin can change without a redeploy."""
    __tablename__ = "app_settings"

    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class ModulePolicy(db.Model):
    """The admin's policy for one switchable feature module (app/modules/__init__.py); no row = the module's default."""
    __tablename__ = "module_policies"

    module_id = db.Column(db.String(40), primary_key=True)
    policy = db.Column(db.String(16), nullable=False)
    # Reserved for module settings an admin can change later (JSON object).
    config_json = db.Column("config", db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class UserModule(db.Model):
    """A user's own choice for a module the admin left up to them; no row = the policy's default."""
    __tablename__ = "user_modules"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    module_id = db.Column(db.String(40), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User", backref=db.backref("module_choices", cascade="all, delete-orphan", lazy="dynamic"))


class ModulePackage(db.Model):
    """One installed version of a custom module (app/modules/custom). Its files are in MODULES_DIR/<id>/<version>/.

    The active version is the one the apps open; the one before it is kept (inactive) so an update can be undone."""
    __tablename__ = "module_packages"

    module_id = db.Column(db.String(40), primary_key=True)
    version = db.Column(db.String(40), primary_key=True)
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    name = db.Column(db.String(60), nullable=False)
    host_api = db.Column(db.Integer, nullable=False)
    # module.json as checked on install (JSON object).
    manifest_json = db.Column("manifest", db.Text, nullable=False)
    size = db.Column(db.Integer, nullable=False)
    files = db.Column(db.Integer, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    installed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    installed_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    @property
    def manifest(self):
        return json.loads(self.manifest_json)


class ModuleGrant(db.Model):
    """What a person let a custom module do (its module.json permissions they agreed to). A version that asks for
    more needs their consent again; removing the module drops the row."""
    __tablename__ = "module_grants"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    module_id = db.Column(db.String(40), primary_key=True)
    permissions_json = db.Column("permissions", db.Text, nullable=False, default="[]")
    version = db.Column(db.String(40), nullable=False)  # the version they agreed to
    granted_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    @property
    def permissions(self):
        return json.loads(self.permissions_json or "[]")


class ModuleAudit(db.Model):
    """One row per call a custom module made to the server (app/modules/custom/rpc.py). Ids only, never note text."""
    __tablename__ = "module_audit"
    __table_args__ = (db.Index("ix_module_audit_module_created", "module_id", "created_at"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    module_id = db.Column(db.String(40), nullable=False)
    version = db.Column(db.String(40), nullable=True)
    method = db.Column(db.String(40), nullable=False)
    kind = db.Column(db.String(8), nullable=False)  # read | write (notes) | store (its own data) | upload | hook (webhooks)
    outcome = db.Column(db.String(16), nullable=False)  # ok | denied | limited | error | conflict
    note_id = db.Column(db.String(36), nullable=True)
    count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


class ModuleData(db.Model):
    """What a custom module keeps for one person: a JSON value by key (app/modules/custom/storage.py)."""
    __tablename__ = "module_data"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    module_id = db.Column(db.String(40), primary_key=True, index=True)
    key = db.Column(db.String(128), primary_key=True)
    value_json = db.Column("value", db.Text, nullable=False)
    size = db.Column(db.Integer, nullable=False)  # bytes: key + value
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class ModuleHook(db.Model):
    """A custom module's webhook: its signing secret and how the last deliveries went. The address and what is sent
    are in the package's module.json. Kept (inactive) when a version without a webhook is installed."""
    __tablename__ = "module_hooks"

    module_id = db.Column(db.String(40), primary_key=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    secret = db.Column(db.String(80), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_ok_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(200), nullable=True)  # cleared by the next success
    last_error_at = db.Column(db.DateTime, nullable=True)


class ModuleDelivery(db.Model):
    """A note change waiting to be sent to a module's webhook. One row per person and note: further changes join it."""
    __tablename__ = "module_deliveries"
    __table_args__ = (db.UniqueConstraint("module_id", "user_id", "note_id", name="uq_module_delivery"),)

    id = db.Column(db.Integer, primary_key=True)
    module_id = db.Column(db.String(40), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    note_id = db.Column(db.String(36), nullable=False)
    kind = db.Column(db.String(8), nullable=False)  # created | updated | deleted
    uid = db.Column(db.String(32), nullable=False)  # with rev, the message id
    rev = db.Column(db.Integer, nullable=False, default=1)  # goes up with every change that joins
    changed_at = db.Column(db.DateTime, nullable=False)
    due_at = db.Column(db.DateTime, nullable=False, index=True)
    latest_at = db.Column(db.DateTime, nullable=False)  # further changes can't put it off beyond this
    attempts = db.Column(db.Integer, nullable=False, default=0)


class ModuleAsk(db.Model):
    """What someone asked an admin to install (app/modules/custom/asked.py). One row per person and module: asking again makes
    a new one in its place, with an id of its own. The zip of one that waits is MODULES_DIR/_asked/<id>.zip."""
    __tablename__ = "module_asks"
    __table_args__ = (db.UniqueConstraint("user_id", "module_id", name="uq_module_ask"),)

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    via = db.Column(db.String(40), nullable=False)  # the module that offered it
    module_id = db.Column(db.String(40), nullable=False)
    version = db.Column(db.String(40), nullable=False)
    names_json = db.Column("names", db.Text, nullable=False)  # {name, name_localized?} as in its module.json
    sha256 = db.Column(db.String(64), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    words = db.Column(db.String(300), nullable=False, default="")  # what the person wrote
    state = db.Column(db.String(10), nullable=False, default="waiting", index=True)  # waiting | installed | declined
    answer = db.Column(db.String(300), nullable=False, default="")  # what the admin wrote
    asked_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    seen_at = db.Column(db.DateTime, nullable=True)  # when the person was told how it was decided
    # What is in the zip, as look_at() said it then, so that a list of them reads no zips. With a picture it can be 180 KB: it
    # comes last in the row, so that what /api/auth/me reads is found without going through it.
    about_json = db.deferred(db.Column("about", db.Text, nullable=False))

    user = db.relationship("User", foreign_keys=[user_id])


class ModuleGalleryItem(db.Model):
    """Something a person shared in a custom module, for others to take a copy of (app/modules/custom/gallery.py)."""
    __tablename__ = "module_gallery"
    __table_args__ = (db.Index("ix_module_gallery_popular", "module_id", "hidden", "takes"),
                      db.Index("ix_module_gallery_new", "module_id", "hidden", "updated_at"))

    id = db.Column(db.String(36), primary_key=True, default=new_id)
    module_id = db.Column(db.String(40), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)  # the module's word for what it is
    title = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(500), nullable=False, default="")
    # {title_localized, description_localized}: the two in other languages, where there are any.
    said_json = db.Column("said", db.Text, nullable=False, default="{}")
    languages_json = db.Column("languages", db.Text, nullable=False, default="[]")
    # All titles and descriptions, the way they are looked for (gallery.folded).
    search = db.deferred(db.Column(db.Text, nullable=False, default=""))
    card_json = db.Column("card", db.Text, nullable=False, default="{}")  # the module's own JSON, as the content is
    size = db.Column(db.Integer, nullable=False)  # bytes: card + content
    revision = db.Column(db.Integer, nullable=False, default=1)  # goes up when it is shared again
    made_with = db.Column(db.String(40), nullable=False)  # the module's version then
    takes = db.Column(db.Integer, nullable=False, default=0)
    hidden = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # The thing itself. Last in the row, because SQLite reads through it for every column after it.
    content_json = db.deferred(db.Column("content", db.Text, nullable=False))

    author = db.relationship("User")
    reports = db.relationship("ModuleGalleryReport", cascade="all, delete-orphan", passive_deletes=True,
                              order_by="ModuleGalleryReport.created_at.desc()")


class ModuleGalleryReport(db.Model):
    """What a person told the admins about something in a module's gallery: once for each person and thing."""
    __tablename__ = "module_gallery_reports"

    item_id = db.Column(db.String(36), db.ForeignKey("module_gallery.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    reason = db.Column(db.String(500), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def to_dict(self):
        return {"user_id": self.user_id, "reason": self.reason, "created_at": iso(self.created_at)}


class OAuthClient(db.Model):
    """An OAuth client: registered through DCR, or identified by a Client ID Metadata Document URL."""
    __tablename__ = "oauth_clients"

    client_id = db.Column(db.String(512), primary_key=True)
    kind = db.Column(db.String(8), nullable=False)  # dcr | cimd
    name = db.Column(db.String(255), nullable=False, default="")
    redirect_uris_json = db.Column("redirect_uris", db.Text, nullable=False, default="[]")
    client_uri = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    fetched_at = db.Column(db.DateTime, nullable=True)  # CIMD: when the metadata document was last read

    @property
    def redirect_uris(self):
        try:
            return json.loads(self.redirect_uris_json or "[]")
        except ValueError:
            return []

    @redirect_uris.setter
    def redirect_uris(self, value):
        self.redirect_uris_json = json.dumps(list(value or []))


class OAuthCode(db.Model):
    __tablename__ = "oauth_codes"

    code_hash = db.Column(db.String(64), primary_key=True)
    client_id = db.Column(db.String(512), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    grant_id = db.Column(db.Integer, db.ForeignKey("mcp_grants.id", ondelete="CASCADE"), nullable=False)
    scopes = db.Column(db.String(255), nullable=False)
    code_challenge = db.Column(db.String(128), nullable=False)
    redirect_uri = db.Column(db.String(1024), nullable=False)
    resource = db.Column(db.String(512), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, nullable=False, default=False)


class McpGrant(db.Model):
    """One connected app (OAuth) or personal access token. Revoking it kills all its tokens."""
    __tablename__ = "mcp_grants"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(8), nullable=False)  # oauth | pat
    client_id = db.Column(db.String(512), nullable=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    scopes = db.Column(db.String(255), nullable=False)
    token_version = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)
    last_ip = db.Column(db.String(64), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)  # access tokens' hard expiry (PATs)
    revoked_at = db.Column(db.DateTime, nullable=True)
    # JSON list of labels. When set, this connection only sees notes carrying one of them (or a nested child). Read it
    # as label_limit.
    label_limit_json = db.Column(db.Text, nullable=True)
    # Interactive cards: the user's switch for this app, and what the app said about itself when it connected
    # (ui_capable: it can show MCP Apps cards; None until it has said either way).
    views_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    ui_capable = db.Column(db.Boolean, nullable=True)
    client_name = db.Column(db.String(120), nullable=True)
    client_version = db.Column(db.String(60), nullable=True)

    user = db.relationship("User", backref=db.backref("mcp_grants", cascade="all, delete-orphan", lazy="dynamic"))

    @property
    def scope_list(self):
        return [s for s in (self.scopes or "").split() if s]

    @property
    def label_limit(self):
        """The labels this connection is limited to, None for every note. [] when there is a limit that can't be read: it
        sees nothing then, since what it was meant to see is unknown."""
        if not self.label_limit_json:
            return None
        try:
            value = json.loads(self.label_limit_json)
        except ValueError:
            return []
        return value if isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value) else []

    @label_limit.setter
    def label_limit(self, labels):
        self.label_limit_json = json.dumps(list(labels)) if labels else None

    def to_dict(self, prefix=None):
        return {
            "id": self.id, "kind": self.kind, "name": self.name, "scopes": self.scope_list,
            "client_id": self.client_id if self.kind == "oauth" else None,
            "created_at": iso(self.created_at), "last_used_at": iso(self.last_used_at),
            "expires_at": iso(self.expires_at), "revoked": self.revoked_at is not None, "prefix": prefix,
            "label_limit": self.label_limit, "views_enabled": bool(self.views_enabled),
            "ui_capable": self.ui_capable, "client_name": self.client_name, "client_version": self.client_version,
        }


class McpToken(db.Model):
    __tablename__ = "mcp_tokens"

    token_hash = db.Column(db.String(64), primary_key=True)
    grant_id = db.Column(db.Integer, db.ForeignKey("mcp_grants.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(8), nullable=False)  # access | refresh | pat
    prefix = db.Column(db.String(16), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # Refresh tokens: set when rotated. Presenting a rotated token again revokes the whole grant.
    replaced_at = db.Column(db.DateTime, nullable=True)

    grant = db.relationship("McpGrant", backref=db.backref("tokens", cascade="all, delete-orphan", lazy="dynamic"))


class McpAudit(db.Model):
    """One row per MCP tool call that got as far as the tool. Holds ids and counts, never a title, text, label or name (see guard.Refused)."""
    __tablename__ = "mcp_audit"
    __table_args__ = (db.Index("ix_mcp_audit_grant_created", "grant_id", "created_at"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    grant_id = db.Column(db.Integer, db.ForeignKey("mcp_grants.id", ondelete="CASCADE"), nullable=True, index=True)
    client_name = db.Column(db.String(255), nullable=True)
    tool = db.Column(db.String(64), nullable=False)
    kind = db.Column(db.String(8), nullable=False)  # read | write | trash | share
    outcome = db.Column(db.String(16), nullable=False)  # ok | denied | confirm | limited | error
    note_ids = db.Column(db.Text, nullable=True)  # JSON list
    count = db.Column(db.Integer, nullable=False, default=0)
    summary = db.Column(db.String(255), nullable=True)
    ip = db.Column(db.String(64), nullable=True)
    duration_ms = db.Column(db.Integer, nullable=True)
    # The interactive card this call showed ("note", "list"), or for ui_* tools the card the action came from.
    view = db.Column(db.String(16), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    def to_dict(self):
        try:
            ids = json.loads(self.note_ids) if self.note_ids else []
        except ValueError:
            ids = []
        return {"id": self.id, "tool": self.tool, "kind": self.kind, "outcome": self.outcome, "note_ids": ids,
                "count": self.count, "summary": self.summary, "client_name": self.client_name,
                "duration_ms": self.duration_ms, "view": self.view,
                "from_card": self.tool.startswith("ui_"), "created_at": iso(self.created_at)}
