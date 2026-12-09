"""Live editing: several people typing in one note at once.

Each open editor keeps a Yjs document with two texts, "title" and "content", and polls
POST /api/notes/<id>/live with the updates it made since its last call. The server keeps the shared
document as a snapshot plus an append-only log of updates (so concurrent requests on different workers
never overwrite each other), sends each editor the updates it hasn't seen, and copies the merged text
into the note row so search, sync, history and other devices see it. Changes made to the note some other
way (another device, the Android app, an AI app) are folded into the document as a server edit.
"""
import base64
import binascii
import hashlib
import json
import secrets
from datetime import timedelta

from flask import Blueprint, jsonify, request
from pycrdt import Doc, Text
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from .extensions import db
from .merge import line_ops, merge3
from .models import Note, NoteLiveClient, NoteLiveDoc, NoteLiveUpdate, User, iso, utcnow
from .utils import APIError, login_required

bp = Blueprint("live", __name__, url_prefix="/api")

ACTIVE_SECONDS = 10          # an editor that hasn't polled for this long is gone
IDLE_RESET = timedelta(hours=1)  # a session nobody touched for this long starts over from the note
COMPACT_AFTER = 200          # fold the update log into the snapshot past this many rows
MAX_UPDATE_BYTES = 256 * 1024
MAX_UPDATES = 100
MAX_CONTENT = 2_000_000
TITLE_MAX = 255
SERVER_CLIENT = "server"

# Dark Material shades (white text on them is at least 4.5:1), picked per user so a person keeps one colour.
# Keep in sync with PERSON_COLORS in the web app's src/people.js.
COLORS = ["#c62828", "#1565c0", "#2e7d32", "#6a1b9a", "#00695c", "#bf360c", "#283593", "#827717", "#ad1457", "#5d4037"]


def color_for(user_id):
    return COLORS[(user_id * 7) % len(COLORS)]


def _hash(title, content):
    return hashlib.sha256(f"{title}\x00{content}".encode()).hexdigest()


def _texts(doc):
    return doc.get("title", type=Text), doc.get("content", type=Text)


def _read(doc):
    t, c = _texts(doc)
    return str(t), str(c)


def _b(s):
    return len(s.encode("utf-8"))


def _set_text(ytext, old, new):
    """Turn ytext from `old` into `new` with small edits (pycrdt offsets are UTF-8 bytes)."""
    for start, end, ins in line_ops(old, new):
        if end > start:
            del ytext[_b(old[:start]):_b(old[:end])]
        if ins:
            ytext.insert(_b(old[:start]), ins)


def _merge_into(ytext, base, target):
    """Apply the change base -> target to a text that now holds live edits too, keeping both sides."""
    current = str(ytext)
    _set_text(ytext, current, merge3(base, current, target))


def _fresh_state(title, content):
    doc = Doc()
    t, c = _texts(doc)
    with doc.transaction():
        if title:
            t.insert(0, title)
        if content:
            c.insert(0, content)
    return doc.get_update()


def _build(ld):
    doc = Doc()
    doc.apply_update(ld.state)
    rows = (NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == ld.note_id, NoteLiveUpdate.id > ld.state_seq)
            .order_by(NoteLiveUpdate.id).all())
    for r in rows:
        doc.apply_update(r.data)
    return doc, rows


def _decode(items):
    if not isinstance(items, list) or len(items) > MAX_UPDATES:
        raise APIError(f"updates must be a list of at most {MAX_UPDATES} base64 strings")
    out = []
    for u in items:
        try:
            raw = base64.b64decode(u, validate=True) if isinstance(u, str) else None
        except (binascii.Error, ValueError):
            raw = None
        if not raw or len(raw) > MAX_UPDATE_BYTES:
            raise APIError("Each update must be non-empty base64 under 256 KB")
        out.append(raw)
    return out


def _clean_cursor(c):
    """{anchor, head}: base64 Yjs relative positions, or null; plus an optional field name."""
    if not isinstance(c, dict):
        return None
    out = {}
    for k in ("anchor", "head"):
        v = c.get(k)
        if isinstance(v, str) and len(v) <= 400:
            out[k] = v
    if c.get("field") in ("title", "content"):
        out["field"] = c["field"]
    return out if "anchor" in out or "head" in out else None


def _session_doc(note, now, fresh_ok):
    """Load the note's live document, starting one from the note's text when there is none (or when the
    old one sat idle with nobody in it and this caller is joining)."""
    ld = db.session.get(NoteLiveDoc, note.id)
    if ld is not None and fresh_ok and ld.updated_at < now - IDLE_RESET:
        active = NoteLiveClient.query.filter(NoteLiveClient.note_id == note.id,
                                             NoteLiveClient.seen_at >= now - timedelta(seconds=ACTIVE_SECONDS)).count()
        if not active:
            NoteLiveUpdate.query.filter_by(note_id=note.id).delete()
            db.session.delete(ld)
            db.session.commit()
            ld = None
    if ld is None:
        title = (note.title or "")[:TITLE_MAX]
        content = note.content or ""
        ld = NoteLiveDoc(note_id=note.id, state=_fresh_state(title, content), state_seq=0,
                         synced_hash=_hash(title, content), session=secrets.token_urlsafe(9),
                         synced_title=title, synced_content=content, created_at=now, updated_at=now)
        db.session.add(ld)
        try:
            db.session.commit()
        except IntegrityError:  # another editor started it at the same moment
            db.session.rollback()
            ld = db.session.get(NoteLiveDoc, note.id)
    return ld


def _claim(ld, old_hash, new_hash, title, content):
    """Move synced_hash from old to new; False if another request already did."""
    res = db.session.execute(
        db.update(NoteLiveDoc).where(NoteLiveDoc.note_id == ld.note_id, NoteLiveDoc.synced_hash == old_hash)
        .values(synced_hash=new_hash, synced_title=title, synced_content=content)
        .execution_options(synchronize_session=False))
    return res.rowcount == 1


def _compact(note_id):
    ld = db.session.get(NoteLiveDoc, note_id)
    if ld is None:
        return
    db.session.refresh(ld)
    doc, rows = _build(ld)
    if len(rows) <= COMPACT_AFTER:
        return
    top = rows[-1].id
    res = db.session.execute(
        db.update(NoteLiveDoc).where(NoteLiveDoc.note_id == note_id, NoteLiveDoc.state_seq < top)
        .values(state=doc.get_update(), state_seq=top).execution_options(synchronize_session=False))
    if res.rowcount == 1:
        NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == note_id, NoteLiveUpdate.id <= top).delete()
    db.session.commit()


def _peers(note, client, now):
    rows = NoteLiveClient.query.filter(NoteLiveClient.note_id == note.id, NoteLiveClient.client_id != client,
                                       NoteLiveClient.seen_at >= now - timedelta(seconds=ACTIVE_SECONDS)).all()
    users = {u.id: u for u in User.query.filter(User.id.in_({r.user_id for r in rows})).all()} if rows else {}
    out = []
    for r in rows:
        u = users.get(r.user_id)
        if u is None:
            continue
        try:
            cursor = json.loads(r.cursor) if r.cursor else None
        except ValueError:
            cursor = None
        out.append({"client": r.client_id, "user_id": u.id, "username": u.username,
                    "display_name": u.display_name or u.username, "color": color_for(u.id), "cursor": cursor,
                    "seen_at": iso(r.seen_at)})
    return out


LIVE_PREFIX = "Live: "


def _live_snapshot(note, ld, user, now, snapshot):
    """One history version per live session: the text from before the session, named after everyone who
    typed in it ("Live: Alice, Joseph")."""
    from .models import NoteVersion
    name = (user.display_name or user.username)[:40]
    latest = note.versions.first()
    if latest is not None and latest.created_at >= ld.created_at and (latest.source or "").startswith(LIVE_PREFIX):
        names = [n for n in latest.source[len(LIVE_PREFIX):].split(", ") if n]
        if name not in names and len(LIVE_PREFIX) + len(", ".join(names + [name])) <= 120:
            latest.source = LIVE_PREFIX + ", ".join(names + [name])
        return
    before = note.versions.count()
    snapshot(note, now, force=True, source=LIVE_PREFIX + name)
    latest = note.versions.first()
    if latest is not None and note.versions.count() == before and not latest.source and latest.created_at >= ld.created_at:
        # The latest version already held this text; mark it as the start of the session.
        latest.source = LIVE_PREFIX + name


@bp.post("/notes/<note_id>/live")
@login_required
def live(user, note_id):
    from .notes import _get_note, _touch, refresh_ocr_text, snapshot, RANK

    note = _get_note(user, note_id)
    if note.encrypted or note.locked or note.deleted_at is not None or note.purged:
        raise APIError("Live editing is off for locked or deleted notes", 409)
    perm = note.permission_for(user)
    data = request.get_json(silent=True) or {}
    client = data.get("client")
    if not isinstance(client, str) or not (8 <= len(client) <= 64) or client == SERVER_CLIENT:
        raise APIError("client must be an id of 8-64 characters")
    since = data.get("since")
    if since is not None and (not isinstance(since, int) or isinstance(since, bool) or since < 0):
        raise APIError("since must be a number or null")
    updates = _decode(data.get("updates") or [])
    if updates and RANK[perm] < RANK["edit"]:
        raise APIError("You only have view access", 403)
    now = utcnow()

    ld = _session_doc(note, now, fresh_ok=since is None and not updates)
    session_ok = data.get("session") == ld.session
    reset = data.get("session") is not None and not session_ok

    c = db.session.get(NoteLiveClient, (note.id, client))
    if c is None:
        c = NoteLiveClient(note_id=note.id, client_id=client, user_id=user.id)
        db.session.add(c)
    elif c.user_id != user.id:
        raise APIError("client id is in use", 409)
    cur = _clean_cursor(data.get("cursor"))
    c.cursor = json.dumps(cur) if cur else None
    c.seen_at = now
    if secrets.randbelow(50) == 0:
        NoteLiveClient.query.filter(NoteLiveClient.seen_at < now - timedelta(minutes=10)).delete()

    doc, rows = _build(ld)
    if updates and session_ok:
        for raw in updates:
            try:
                doc.apply_update(raw)
            except Exception:  # noqa: BLE001 - pycrdt raises plain exceptions for bad bytes
                db.session.rollback()
                raise APIError("Could not apply an update", 400)
            db.session.add(NoteLiveUpdate(note_id=note.id, client_id=client, user_id=user.id, data=raw, created_at=now))
        title, content = _read(doc)
        if len(content) > MAX_CONTENT:
            db.session.rollback()
            raise APIError("Note is too long", 413)
        ld.updated_at = now

    # Copy between the note row and the document.
    title, content = _read(doc)
    title = title[:TITLE_MAX]
    doc_hash = _hash(title, content)
    note_hash = _hash(note.title or "", note.content or "")
    if note_hash != ld.synced_hash and note_hash != doc_hash:
        # Changed outside live editing since we last synced: fold that change into the document.
        if _claim(ld, ld.synced_hash, note_hash, note.title or "", note.content or ""):
            yt, yc = _texts(doc)
            sv = doc.get_state()
            base_t, base_c = ld.synced_title or "", ld.synced_content or ""
            with doc.transaction():
                cur_t = str(yt)
                # Titles are one line: take the outside title unless only the live one changed.
                if (note.title or "") != base_t:
                    _set_text(yt, cur_t, note.title or "")
                _merge_into(yc, base_c, note.content or "")
            db.session.add(NoteLiveUpdate(note_id=note.id, client_id=SERVER_CLIENT, data=doc.get_update(sv),
                                          created_at=now))
            ld.updated_at = now
            title, content = _read(doc)
            title = title[:TITLE_MAX]
            new_hash = _hash(title, content)
            if new_hash != note_hash and _claim(ld, note_hash, new_hash, title, content):
                # The merge kept live edits too: write the merged text back.
                snapshot(note, now)
                note.title, note.content = title, content
                refresh_ocr_text(note)
                note.updated_at = now
                _touch(note, now)
    elif doc_hash != ld.synced_hash and doc_hash != note_hash:
        if _claim(ld, ld.synced_hash, doc_hash, title, content):
            _live_snapshot(note, ld, user, now, snapshot)
            note.title, note.content = title, content
            refresh_ocr_text(note)
            note.updated_at = now
            _touch(note, now)
    elif doc_hash == note_hash and ld.synced_hash != doc_hash:
        _claim(ld, ld.synced_hash, doc_hash, title, content)
    db.session.commit()

    # Answer from a fresh read, so updates other workers committed meanwhile aren't skipped.
    ld = db.session.get(NoteLiveDoc, note.id)
    db.session.refresh(ld)
    top = db.session.query(func.max(NoteLiveUpdate.id)).filter(NoteLiveUpdate.note_id == note.id).scalar() or 0
    top = max(top, ld.state_seq)
    out = {"session": ld.session, "since": top, "reset": reset, "permission": perm,
           "peers": _peers(note, client, now), "updated_at": iso(note.updated_at)}
    if since is None or not session_ok or since < ld.state_seq:
        full, _ = _build(ld)
        out["state"] = base64.b64encode(full.get_update()).decode()
        out["updates"] = []
    else:
        fresh = (NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == note.id, NoteLiveUpdate.id > since,
                                             NoteLiveUpdate.client_id != client)
                 .order_by(NoteLiveUpdate.id).all())
        out["updates"] = [base64.b64encode(r.data).decode() for r in fresh]
    count = db.session.query(func.count(NoteLiveUpdate.id)).filter(NoteLiveUpdate.note_id == note.id).scalar()
    if count > COMPACT_AFTER:
        _compact(note.id)
    return jsonify(out)


@bp.delete("/notes/<note_id>/live")
@login_required
def leave(user, note_id):
    from .notes import _valid_id

    client = request.args.get("client", "")
    NoteLiveClient.query.filter_by(note_id=_valid_id(note_id), client_id=client, user_id=user.id).delete()
    db.session.commit()
    return jsonify({"ok": True})


def prune(now=None):
    """Drop live sessions nobody has touched for a day (the note row already holds their text)."""
    now = now or utcnow()
    old = [r.note_id for r in NoteLiveDoc.query.filter(NoteLiveDoc.updated_at < now - timedelta(days=1)).all()]
    for nid in old:
        NoteLiveUpdate.query.filter_by(note_id=nid).delete()
        NoteLiveDoc.query.filter_by(note_id=nid).delete()
    NoteLiveClient.query.filter(NoteLiveClient.seen_at < now - timedelta(minutes=10)).delete()
    db.session.commit()
    return len(old)
