"""Live editing: several people typing in one note at once.

Each open editor keeps a Yjs document with two texts, "title" and "content", and polls
POST /api/notes/<id>/live with the updates it made since its last call. The server keeps the shared
document as a snapshot plus an append-only log of updates (so concurrent requests on different workers
never overwrite each other), sends each editor the updates it hasn't seen, and copies the merged text
into the note row so search, sync, history and other devices see it. Changes made to the note some other
way (another device, an AI app, a module) are folded into the document as a server edit.

The web app prefers a WebSocket to the live server (live_server/), which runs this same exchange() and
pushes new updates and presence as they happen; polling is its fallback and what other clients use.
"""
import base64
import binascii
import hashlib
import json
import secrets
import threading
from datetime import timedelta

from flask import Blueprint, jsonify, request
from pycrdt import Doc, Text
from sqlalchemy import func

from . import live_wake
from .extensions import db, write_lock
from .merge import line_ops, merge3
from .modules import enabled_by_id
from .models import Note, NoteLiveClient, NoteLiveDoc, NoteLiveUpdate, User, iso, utcnow
from .utils import APIError, login_required

bp = Blueprint("live", __name__, url_prefix="/api")

ACTIVE_SECONDS = 10          # an editor that hasn't polled for this long is gone
IDLE_RESET = timedelta(hours=1)  # a session nobody touched for this long starts over from the note
COMPACT_AFTER = 200          # fold the update log into the snapshot past this many rows
MAX_UPDATE_BYTES = 2 * 1024 * 1024  # a long text pasted at once is one update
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


class _DocCache:
    """Merged document state per note, kept by each process between requests.

    Rebuilding a document from its snapshot plus up to COMPACT_AFTER logged updates was most of the cost
    of a live poll. The cache keeps (session, snapshot seq, last applied row id, merged state) per note,
    so a request applies only the rows logged since. A new session or a compaction (new snapshot seq)
    starts over from the database. Each request gets its own Doc built from the cached bytes, so a request
    that fails never leaves unsaved edits behind.
    """

    def __init__(self, size=256):
        self.size = size
        self.items = {}  # note id -> (session, state_seq, last row id, state bytes)
        self.lock = threading.Lock()

    def get(self, ld):
        hit = self.items.get(ld.note_id)
        if hit is None or hit[0] != ld.session or hit[1] != ld.state_seq:
            return None
        return hit

    def put(self, ld, last_id, state):
        with self.lock:
            old = self.items.pop(ld.note_id, None)
            if old is not None and old[:2] == (ld.session, ld.state_seq) and old[2] > last_id:
                self.items[ld.note_id] = old  # another thread already cached a newer state
                return
            self.items[ld.note_id] = (ld.session, ld.state_seq, last_id, state)
            while len(self.items) > self.size:
                self.items.pop(next(iter(self.items)))

    def drop(self, note_id):
        with self.lock:
            self.items.pop(note_id, None)


doc_cache = _DocCache()


def _build(ld):
    """The note's live document as it stands in the database (snapshot + logged updates)."""
    doc = Doc()
    hit = doc_cache.get(ld)
    if hit is not None:
        after, state = hit[2], hit[3]
    else:
        after, state = ld.state_seq, ld.state
    doc.apply_update(state)
    rows = (NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == ld.note_id, NoteLiveUpdate.id > after)
            .order_by(NoteLiveUpdate.id).all())
    for r in rows:
        doc.apply_update(r.data)
    if rows or hit is None:
        doc_cache.put(ld, rows[-1].id if rows else after, doc.get_update())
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
            raise APIError("Each update must be non-empty base64 under 2 MB")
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
    old one sat idle with nobody in it and this caller is joining). The caller holds the write lock."""
    ld = db.session.get(NoteLiveDoc, note.id)
    if ld is not None and fresh_ok and ld.updated_at < now - IDLE_RESET:
        active = NoteLiveClient.query.filter(NoteLiveClient.note_id == note.id,
                                             NoteLiveClient.seen_at >= now - timedelta(seconds=ACTIVE_SECONDS)).count()
        if not active:
            NoteLiveUpdate.query.filter_by(note_id=note.id).delete()
            db.session.delete(ld)
            db.session.flush()
            ld = None
    if ld is None:
        title = (note.title or "")[:TITLE_MAX]
        content = note.content or ""
        ld = NoteLiveDoc(note_id=note.id, state=_fresh_state(title, content), state_seq=0,
                         synced_hash=_hash(title, content), session=secrets.token_urlsafe(9),
                         synced_title=title, synced_content=content, created_at=now, updated_at=now)
        db.session.add(ld)
        db.session.flush()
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
    count, top = db.session.query(func.count(NoteLiveUpdate.id), func.max(NoteLiveUpdate.id)).filter(
        NoteLiveUpdate.note_id == note_id, NoteLiveUpdate.id > ld.state_seq).one()
    if count <= COMPACT_AFTER:
        return
    doc, _ = _build(ld)
    res = db.session.execute(
        db.update(NoteLiveDoc).where(NoteLiveDoc.note_id == note_id, NoteLiveDoc.state_seq < top)
        .values(state=doc.get_update(), state_seq=top).execution_options(synchronize_session=False))
    if res.rowcount == 1:
        NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == note_id, NoteLiveUpdate.id <= top).delete()
    db.session.commit()


def _peers(note, client, now):
    return peers_of(note.id, now, exclude=client)


def peers_of(note_id, now, exclude=None):
    """Everyone editing the note right now (polling or WebSocket), except the client `exclude`."""
    return [p for p in peers_for([note_id], now).get(note_id, []) if p["client"] != exclude]


def peers_for(note_ids, now):
    """{note id: [peer, ...]} for several notes in two queries."""
    rows = NoteLiveClient.query.filter(NoteLiveClient.note_id.in_(list(note_ids)),
                                       NoteLiveClient.seen_at >= now - timedelta(seconds=ACTIVE_SECONDS)).all()
    users = {u.id: u for u in User.query.filter(User.id.in_({r.user_id for r in rows})).all()} if rows else {}
    out = {}
    for r in rows:
        u = users.get(r.user_id)
        if u is None:
            continue
        try:
            cursor = json.loads(r.cursor) if r.cursor else None
        except ValueError:
            cursor = None
        out.setdefault(r.note_id, []).append({
            "client": r.client_id, "user_id": u.id, "username": u.username,
            "display_name": u.display_name or u.username, "color": color_for(u.id), "cursor": cursor,
            "seen_at": iso(r.seen_at)})
    return out


LIVE_PREFIX = "Live: "
LIVE_VERSION_SECONDS = 600


def _live_snapshot(note, ld, user, now, snapshot, new_content):
    """The history of a live session: the text from before it, then what it held every LIVE_VERSION_SECONDS and
    before a lot is deleted. Each version is named after everyone who typed after it, up to the next one ("Live:
    Alice, Joseph")."""
    from .notes import loses_text
    name = (user.display_name or user.username)[:40]
    latest = note.versions.first()
    if (latest is not None and latest.created_at >= ld.created_at and (latest.source or "").startswith(LIVE_PREFIX)
            and now - latest.created_at < timedelta(seconds=LIVE_VERSION_SECONDS)
            and not loses_text(note.content, new_content)):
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
    return jsonify(exchange(user, note_id, request.get_json(silent=True) or {}))


def exchange(user, note_id, data, with_peers=True):
    """One live-editing exchange: take the caller's updates and cursor, return what it hasn't seen.

    Used by the polling endpoint above and by the WebSocket server (live_server/), so both kinds of
    editor share one document, one update log and one presence list. The WebSocket server pushes
    presence on its own, so it leaves the peer list out (with_peers=False) after an editor's first call.
    """
    from .notes import _get_note, _touch, refresh_ocr_text, snapshot, RANK

    updates = _decode(data.get("updates") or [])
    write_lock()  # the note is read, merged and written below; a save in between would be dropped
    note = _get_note(user, note_id)
    if note.encrypted or note.locked or note.deleted_at is not None or note.purged:
        raise APIError("Live editing is off for locked or deleted notes", 409)
    if not enabled_by_id(note.user_id, "live"):
        # A note's live editing follows its owner's switch; the editors fall back to ordinary sync.
        raise APIError("Live editing is turned off for this note", 403)
    perm = note.permission_for(user)
    client = data.get("client")
    if not isinstance(client, str) or not (8 <= len(client) <= 64) or client == SERVER_CLIENT:
        raise APIError("client must be an id of 8-64 characters")
    since = data.get("since")
    if since is not None and (not isinstance(since, int) or isinstance(since, bool) or since < 0):
        raise APIError("since must be a number or null")
    if updates and RANK[perm] < RANK["edit"]:
        raise APIError("You only have view access", 403)
    now = utcnow()

    ld = _session_doc(note, now, fresh_ok=since is None and not updates)
    session_ok = data.get("session") == ld.session
    reset = data.get("session") is not None and not session_ok

    c = db.session.get(NoteLiveClient, (note.id, client))
    changed = c is None  # someone joined
    if c is None:
        c = NoteLiveClient(note_id=note.id, client_id=client, user_id=user.id)
        db.session.add(c)
    elif c.user_id != user.id:
        raise APIError("client id is in use", 409)
    cur = _clean_cursor(data.get("cursor"))
    cur = json.dumps(cur) if cur else None
    changed = changed or cur != c.cursor
    c.cursor = cur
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
            changed = True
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
            changed = True
            ld.updated_at = now
            title, content = _read(doc)
            title = title[:TITLE_MAX]
            new_hash = _hash(title, content)
            if new_hash != note_hash and _claim(ld, note_hash, new_hash, title, content):
                # The merge kept live edits too: write the merged text back.
                snapshot(note, now)
                note.title, note.content = title, content
                refresh_ocr_text(note)
                note.updated_at = note.edited_at = now
                _touch(note, now)
    elif doc_hash != ld.synced_hash and doc_hash != note_hash:
        if _claim(ld, ld.synced_hash, doc_hash, title, content):
            _live_snapshot(note, ld, user, now, snapshot, content)
            note.title, note.content = title, content
            refresh_ocr_text(note)
            note.updated_at = note.edited_at = now
            _touch(note, now)
    elif doc_hash == note_hash and ld.synced_hash != doc_hash:
        _claim(ld, ld.synced_hash, doc_hash, title, content)
    db.session.commit()
    if changed:
        live_wake.notify(note.id)  # WebSocket editors get it now, not at the next check

    # Answer from a fresh read, so updates other workers committed meanwhile aren't skipped.
    ld = db.session.get(NoteLiveDoc, note.id)
    db.session.refresh(ld)
    count, top = db.session.query(func.count(NoteLiveUpdate.id), func.max(NoteLiveUpdate.id)).filter(
        NoteLiveUpdate.note_id == note.id).one()
    top = max(top or 0, ld.state_seq)
    out = {"session": ld.session, "since": top, "reset": reset, "permission": perm,
           "updated_at": iso(note.updated_at)}
    if with_peers:
        out["peers"] = _peers(note, client, now)
    fresh = None
    if since is not None and session_ok and since >= ld.state_seq:
        fresh = (NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == note.id, NoteLiveUpdate.id > since,
                                             NoteLiveUpdate.client_id != client)
                 .order_by(NoteLiveUpdate.id).all())
        # Another worker may have compacted (folded and deleted rows) since the read above.
        if db.session.query(NoteLiveDoc.state_seq).filter(NoteLiveDoc.note_id == note.id).scalar() != ld.state_seq:
            db.session.refresh(ld)
            fresh = None
    if fresh is None:
        full, _ = _build(ld)
        out["state"] = base64.b64encode(full.get_update()).decode()
        out["updates"] = []
        out["since"] = max(out["since"], ld.state_seq)
    else:
        out["updates"] = [base64.b64encode(r.data).decode() for r in fresh]
    if count > COMPACT_AFTER:
        _compact(note.id)
    return out


@bp.delete("/notes/<note_id>/live")
@login_required
def leave(user, note_id):
    from .notes import _valid_id

    client = request.args.get("client", "")
    n = NoteLiveClient.query.filter_by(note_id=_valid_id(note_id), client_id=client, user_id=user.id).delete()
    db.session.commit()
    if n:
        live_wake.notify(note_id)
    return jsonify({"ok": True})


def forget(note_id):
    """End a note's live session and drop its copies of the text (it was locked or deleted for good). The caller
    commits."""
    for model in (NoteLiveUpdate, NoteLiveDoc, NoteLiveClient):
        model.query.filter_by(note_id=note_id).delete()
    doc_cache.drop(note_id)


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
