"""Live editing over WebSocket.

One uvicorn process holds a WebSocket per open live editor. It speaks the same exchange as the polling
endpoint (app.live.exchange), so WebSocket and polling editors share one document, one update log and
one presence list, and polling stays a complete fallback. On top of that the server pushes:

- new updates as soon as they are logged (from this process at once, from gunicorn workers within
  LIVE_TICK_SECONDS),
- peer and cursor changes,
- "stale" when the session started over or the note changed outside live editing, so the editor
  runs an exchange that reloads or folds the change in.

Protocol (JSON text frames):

  client -> {"type": "auth", "token": "<login token>", "client": "<editor id>"}   first, within AUTH_TIMEOUT
  server -> {"type": "ready"}
  client -> {"type": "exchange", "id": 1, "body": {...same body as POST /live...}}
  server -> {"type": "exchange", "id": 1, "ok": true, "res": {...same answer as POST /live...}}
            {"type": "exchange", "id": 1, "ok": false, "status": 403, "error": "..."}
  server -> {"type": "push", "session": s, "since": n, "updates": [b64...], "state"?: b64}
            {"type": "peers", "peers": [...]}
            {"type": "stale"}
  client -> {"type": "ping"}  server -> {"type": "pong"}

Close codes: 4400 bad message, 4401 not signed in (or token revoked), 4403 lost access to the note (or its
owner turned Live editing off).

All database work runs in worker threads inside a Flask app context; the event loop only routes messages.
"""
import asyncio
import base64
import contextlib
import json
import logging
import os
import time

from sqlalchemy import bindparam, func
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from app import create_app, live_wake
from app.extensions import db
from app.live import _build, _hash, exchange, peers_for
from app.models import Note, NoteLiveClient, NoteLiveDoc, NoteLiveUpdate, User, utcnow
from app.modules import enabled_by_id
from app.utils import APIError, user_from_token

from .events import EventHub

log = logging.getLogger("live_server")

AUTH_TIMEOUT = 10        # seconds to send the auth message
PEERS_EVERY = 1.0        # seconds between presence checks per room
HOUSEKEEP_EVERY = 4.0    # seconds between seen_at refresh + access re-check
MAX_MESSAGE = 8 * 1024 * 1024
MAX_CONNECTIONS = 5000


class Conn:
    __slots__ = ("ws", "note_id", "client", "user_id", "tv", "session", "since", "joined", "peers_sig",
                 "lock", "closed")

    def __init__(self, ws, note_id, client, user):
        self.ws = ws
        self.note_id = note_id
        self.client = client
        self.user_id = user.id
        self.tv = user.token_version or 0
        self.session = None   # live session this editor holds, from its last exchange
        self.since = 0        # highest update id this editor has been sent (or sent itself)
        self.joined = False   # has had one successful exchange; only then does it get pushes
        self.peers_sig = None
        self.lock = asyncio.Lock()
        self.closed = False


class Room:
    __slots__ = ("note_id", "conns", "top", "doc_sig", "note_stamp", "peers_at")

    def __init__(self, note_id):
        self.note_id = note_id
        self.conns = set()
        self.top = None         # highest update id seen for this note
        self.doc_sig = None     # (session, state_seq) of the note's live doc
        self.note_stamp = None  # notes.updated_at last seen
        self.peers_at = 0.0


class Hub:
    def __init__(self, flask_app):
        self.app = flask_app
        self.rooms = {}
        self.dirty = set()  # rooms with a local change to push before the next full tick
        self.wake = None
        self.task = None
        self.count = 0
        self.housekeep_at = 0.0
        self.tick = flask_app.config.get("LIVE_TICK_SECONDS", 0.2)

    # --- threads -----------------------------------------------------------------------------------
    def _db(self, fn, *args):
        """Run fn(*args) in a worker thread inside an app context (the session is removed afterwards)."""
        def run():
            with self.app.app_context():
                try:
                    return fn(*args)
                finally:
                    db.session.remove()
        return asyncio.to_thread(run)

    # --- connections -------------------------------------------------------------------------------
    def add(self, conn):
        room = self.rooms.get(conn.note_id)
        if room is None:
            room = self.rooms[conn.note_id] = Room(conn.note_id)
        room.conns.add(conn)
        self.count += 1

    async def remove(self, conn):
        conn.closed = True
        room = self.rooms.get(conn.note_id)
        if room is None or conn not in room.conns:
            return
        room.conns.discard(conn)
        self.count -= 1
        if not room.conns:
            del self.rooms[conn.note_id]
        if conn.joined and not any(c.client == conn.client for c in (room.conns if room.conns else ())):
            await self._db(_leave, conn.note_id, conn.client, conn.user_id)
            self.poke(conn.note_id)

    def poke(self, note_id):
        """Something changed in this room here: push it now rather than at the next tick."""
        self.dirty.add(note_id)
        if self.wake is not None:
            self.wake.set()

    async def send(self, conn, msg):
        if conn.closed or conn.ws.application_state != WebSocketState.CONNECTED:
            return False
        try:
            await conn.ws.send_text(json.dumps(msg, separators=(",", ":")))
            return True
        except Exception:  # noqa: BLE001 - the socket went away mid-send
            conn.closed = True
            return False

    # --- exchange ----------------------------------------------------------------------------------
    async def run_exchange(self, conn, msg_id, body):
        body = dict(body) if isinstance(body, dict) else {}
        body["client"] = conn.client
        try:
            res = await self._db(_exchange, conn.user_id, conn.note_id, body, not conn.joined)
        except APIError as e:
            await self.send(conn, {"type": "exchange", "id": msg_id, "ok": False, "status": e.status,
                                   "error": e.message})
            if e.status in (401, 403, 404, 409):
                conn.joined = False
            return
        except Exception:  # noqa: BLE001
            log.exception("exchange failed on note %s", conn.note_id)
            await self.send(conn, {"type": "exchange", "id": msg_id, "ok": False, "status": 500,
                                   "error": "Server error"})
            return
        async with conn.lock:
            # The answer covers every update up to res["since"]; pushes continue from there.
            if conn.session != res["session"]:
                conn.since = res["since"]
            else:
                conn.since = max(conn.since, res["since"])
            conn.session = res["session"]
            conn.joined = True
            if "peers" in res:
                conn.peers_sig = _peers_sig(res["peers"])
            await self.send(conn, {"type": "exchange", "id": msg_id, "ok": True, "res": res})
        if body.get("updates") or body.get("cursor") is not None:
            self.poke(conn.note_id)

    # --- background loop ---------------------------------------------------------------------------
    async def loop(self):
        self.wake = asyncio.Event()
        beat_at = 0.0
        tick_at = 0.0
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=max(0.0, tick_at + self.tick - time.monotonic()))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            now = time.monotonic()
            try:
                if now - beat_at > 30:
                    beat_at = now
                    await self._db(_beat)
                if now - tick_at >= self.tick:
                    # Every room: changes from polling editors, other processes, outside edits, presence.
                    tick_at = now
                    self.dirty.clear()
                    if self.rooms:
                        await self.flush(now)
                elif self.dirty:
                    only, self.dirty = self.dirty, set()
                    await self.flush(now, only)
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("live hub tick failed")
                await asyncio.sleep(1)

    async def flush(self, now, only=None):
        rooms = {nid: r for nid, r in self.rooms.items()
                 if (only is None or nid in only) and any(c.joined for c in r.conns)}
        if not rooms:
            return
        housekeep = only is None and now - self.housekeep_at >= HOUSEKEEP_EVERY
        if housekeep:
            self.housekeep_at = now
        # A local change (cursor moves, someone left) refreshes presence at once; otherwise once a second.
        want_peers = [nid for nid, r in rooms.items() if only is not None or now - r.peers_at >= PEERS_EVERY]
        for nid in want_peers:
            rooms[nid].peers_at = now
        since = {nid: min((c.since for c in r.conns if c.joined), default=0) for nid, r in rooms.items()}
        known = {nid: (r.top, r.doc_sig, r.note_stamp) for nid, r in rooms.items()}
        conns = [(c.note_id, c.client, c.user_id, c.tv) for r in rooms.values() for c in r.conns if c.joined]
        state = await self._db(_scan, since, known, want_peers, conns if housekeep else None)

        for nid, info in state["rooms"].items():
            room = rooms.get(nid)
            if room is None:
                continue
            room.top, room.doc_sig, room.note_stamp = info["top"], info["doc_sig"], info["note_stamp"]
            members = [c for c in list(room.conns) if c.joined and not c.closed]
            stale = info.get("stale")
            if stale:
                # The session started over (everyone reloads), or the note changed outside live editing:
                # one editor's exchange folds the change in and logs it, and the log reaches the rest as a push.
                for c in (members if stale == "all" else members[:1]):
                    await self.send(c, {"type": "stale"})
                if stale == "all":
                    continue
            rows = info.get("rows")
            if rows is not None:
                for c in members:
                    await self._push(c, info, rows)
            peers = info.get("peers")
            if peers is not None:
                for c in members:
                    mine = [p for p in peers if p["client"] != c.client]
                    sig = _peers_sig(mine)
                    if sig != c.peers_sig:
                        c.peers_sig = sig
                        await self.send(c, {"type": "peers", "peers": mine})
        for key in state.get("revoked", ()):
            for c in list(self.rooms.get(key[0], Room(None)).conns):
                if c.client == key[1]:
                    code = 4401 if key[2] == "auth" else 4403
                    c.closed = True
                    try:
                        await c.ws.close(code=code)
                    except Exception:  # noqa: BLE001
                        pass

    async def _push(self, c, info, rows):
        async with c.lock:
            if c.session != info["doc_sig"][0]:
                return  # the editor's next exchange reloads (it is sent "stale")
            msg = {"type": "push", "session": c.session, "since": max(c.since, info["top"])}
            if c.since < info["doc_sig"][1] and info.get("state"):
                # Compacted past what this editor has: send the whole document (Yjs merges it).
                msg["state"] = info["state"]
                msg["updates"] = []
            else:
                msg["updates"] = [d for i, client, d in rows if i > c.since and client != c.client]
                if not msg["updates"] and msg["since"] == c.since:
                    return
            c.since = msg["since"]
            await self.send(c, msg)


# --- database work (runs in threads) -----------------------------------------------------------------

def _beat():
    from app.worker import beat
    beat("live")


def _exchange(user_id, note_id, body, with_peers):
    user = db.session.get(User, user_id)
    if user is None or not user.is_active:
        raise APIError("Session expired, please sign in again", 401)
    return exchange(user, note_id, body, with_peers=with_peers)


def _auth(token):
    user = user_from_token(token) if isinstance(token, str) and token else None
    if user is None:
        return None
    db.session.expunge(user)
    return user


def _leave(note_id, client, user_id):
    NoteLiveClient.query.filter_by(note_id=note_id, client_id=client, user_id=user_id).delete()
    db.session.commit()


def _scan(since, known, want_peers, conns):
    """What changed in each room since the last tick: new update rows, a new session or snapshot, outside
    edits, presence. With `conns`, also refresh seen_at for every connected editor and re-check access."""
    ids = list(since)
    out = {"rooms": {}}
    # One statement, so the document and the note row are read from the same snapshot.
    docs = {d.note_id: d for d in db.session.query(
        NoteLiveDoc.note_id, NoteLiveDoc.session, NoteLiveDoc.state_seq, NoteLiveDoc.synced_hash,
        NoteLiveDoc.updated_at, Note.updated_at.label("note_updated_at"))
        .join(Note, Note.id == NoteLiveDoc.note_id).filter(NoteLiveDoc.note_id.in_(ids)).all()}
    tops = dict(db.session.query(NoteLiveUpdate.note_id, func.max(NoteLiveUpdate.id))
                .filter(NoteLiveUpdate.note_id.in_(ids)).group_by(NoteLiveUpdate.note_id).all())
    for nid in ids:
        d = docs.get(nid)
        if d is None:
            continue
        top = max(tops.get(nid) or 0, d.state_seq)
        doc_sig = (d.session, d.state_seq)
        stamp = d.note_updated_at
        old_top, old_sig, old_stamp = known[nid]
        info = {"top": top, "doc_sig": doc_sig, "note_stamp": stamp}
        if old_sig is not None and old_sig[0] != d.session:
            info["stale"] = "all"
        elif stamp != old_stamp and stamp is not None and (d.updated_at is None or stamp > d.updated_at):
            # The note row changed after live editing last wrote it (or this room is new): if its text
            # differs from what the document last synced, an exchange has to fold the change in.
            note = db.session.get(Note, nid)
            if note is not None and _hash(note.title or "", note.content or "") != d.synced_hash:
                info["stale"] = "one"
        if info.get("stale") != "all" and (top != old_top or doc_sig != old_sig):
            rows = (NoteLiveUpdate.query.filter(NoteLiveUpdate.note_id == nid, NoteLiveUpdate.id > since[nid])
                    .with_entities(NoteLiveUpdate.id, NoteLiveUpdate.client_id, NoteLiveUpdate.data)
                    .order_by(NoteLiveUpdate.id).all())
            info["rows"] = [(r.id, r.client_id, base64.b64encode(r.data).decode()) for r in rows]
            if rows:
                info["top"] = max(top, rows[-1].id)
            # Read the snapshot seq after the rows: a compaction in between deleted rows we then need
            # from the snapshot instead.
            ld = db.session.get(NoteLiveDoc, nid)
            if ld is not None:
                db.session.refresh(ld)
                info["doc_sig"] = (ld.session, ld.state_seq)
                info["top"] = max(info["top"], ld.state_seq)
                if since[nid] < ld.state_seq:
                    full, _ = _build(ld)
                    info["state"] = base64.b64encode(full.get_update()).decode()
        out["rooms"][nid] = info
    now = utcnow()
    if conns is not None:
        out["revoked"] = _housekeep(conns, now)
    want = [nid for nid in want_peers if nid in out["rooms"]]
    if want:
        peers = peers_for(want, now)
        for nid in want:
            out["rooms"][nid]["peers"] = peers.get(nid, [])
    return out


def _housekeep(conns, now):
    revoked = []
    users = {u.id: u for u in User.query.filter(User.id.in_({c[2] for c in conns})).all()}
    notes = {n.id: n for n in Note.query.filter(Note.id.in_({c[0] for c in conns})).all()}
    alive = []
    live_on = {}  # note owner -> Live editing on (the owner's switch decides for everyone on the note)
    for nid, client, uid, tv in conns:
        u = users.get(uid)
        if u is None or not u.is_active or (u.token_version or 0) != tv:
            revoked.append((nid, client, "auth"))
            continue
        n = notes.get(nid)
        if (n is None or n.permission_for(u) is None or n.encrypted or n.locked or n.deleted_at is not None
                or n.purged or not live_on.setdefault(n.user_id, enabled_by_id(n.user_id, "live"))):
            revoked.append((nid, client, "access"))
            continue
        alive.append((nid, client))
    if alive:
        # Keep WebSocket editors in the presence list that polling editors read (one executemany).
        t = NoteLiveClient.__table__
        db.session.execute(t.update().where(t.c.note_id == bindparam("n"), t.c.client_id == bindparam("c"))
                           .values(seen_at=now), [{"n": nid, "c": client} for nid, client in alive])
    for nid, client, _ in revoked:
        NoteLiveClient.query.filter_by(note_id=nid, client_id=client).delete()
    db.session.commit()
    return revoked


def _peers_sig(peers):
    return tuple(sorted((p["client"], p["user_id"], json.dumps(p.get("cursor"), sort_keys=True)) for p in peers))


# --- ASGI app ----------------------------------------------------------------------------------------

def build(flask_app=None):
    flask_app = flask_app or create_app()
    hub = Hub(flask_app)
    events = hub.events = EventHub(hub._db)

    async def hello(ws):
        """Accept a socket and read its first message; None when it was turned away."""
        await ws.accept()
        if hub.count >= MAX_CONNECTIONS:
            await ws.close(code=1013)
            return None
        try:
            return json.loads(await asyncio.wait_for(ws.receive_text(), timeout=AUTH_TIMEOUT))
        except (asyncio.TimeoutError, ValueError, WebSocketDisconnect, KeyError, RuntimeError):
            await _close(ws, 4401)
            return None

    async def event_socket(ws: WebSocket):
        first = await hello(ws)
        if first is None:
            return
        if not isinstance(first, dict) or first.get("type") != "auth":
            await _close(ws, 4400)
            return
        user = await hub._db(_auth, first.get("token"))
        if user is None:
            await _close(ws, 4401)
            return
        events.add(ws, user)
        hub.count += 1
        try:
            await ws.send_text('{"type":"ready"}')
            while True:
                if json.loads(await ws.receive_text()) != {"type": "ping"}:
                    await _close(ws, 4400)
                    break
                await ws.send_text('{"type":"pong"}')
        except ValueError:
            await _close(ws, 4400)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.count -= 1
            events.remove(ws, user.id)

    async def socket(ws: WebSocket):
        note_id = ws.path_params["note_id"]
        first = await hello(ws)
        if first is None:
            return
        client = first.get("client") if isinstance(first, dict) else None
        if not isinstance(first, dict) or first.get("type") != "auth" or not isinstance(client, str) \
                or not (8 <= len(client) <= 64):
            await _close(ws, 4400)
            return
        user = await hub._db(_auth, first.get("token"))
        if user is None:
            await _close(ws, 4401)
            return
        conn = Conn(ws, note_id, client, user)
        hub.add(conn)
        tasks = set()
        try:
            await hub.send(conn, {"type": "ready"})
            while True:
                raw = await ws.receive_text()
                if len(raw) > MAX_MESSAGE:
                    await _close(ws, 1009)
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await _close(ws, 4400)
                    break
                kind = msg.get("type") if isinstance(msg, dict) else None
                if kind == "exchange":
                    # Exchanges from one editor run in order; the next waits for the last one.
                    t = asyncio.create_task(_ordered(conn, tasks, hub.run_exchange(conn, msg.get("id"),
                                                                                   msg.get("body"))))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
                elif kind == "ping":
                    await hub.send(conn, {"type": "pong"})
                else:
                    await _close(ws, 4400)
                    break
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for t in list(tasks):
                await asyncio.gather(t, return_exceptions=True)
            await hub.remove(conn)

    async def health(request):
        return JSONResponse({"status": "ok", "connections": hub.count, "rooms": len(hub.rooms)})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        hub.task = asyncio.gather(hub.loop(), events.loop())
        transport, wake_file = await _listen_for_wakes(hub)
        try:
            yield
        finally:
            hub.task.cancel()
            await asyncio.gather(hub.task, return_exceptions=True)
            if transport is not None:
                transport.close()
            if wake_file:
                with contextlib.suppress(OSError):
                    os.unlink(wake_file)

    app = Starlette(routes=[
        WebSocketRoute("/api/notes/{note_id}/live/ws", socket),
        WebSocketRoute("/api/events/ws", event_socket),
        Route("/healthz", health),
    ], lifespan=lifespan)
    app.state.hub = hub
    return app


class _WakeProtocol(asyncio.DatagramProtocol):
    def __init__(self, hub):
        self.hub = hub
        self.own = live_wake.own_sender_port()  # this process already poked itself

    def datagram_received(self, data, addr):
        note_id = data.decode(errors="ignore")
        if ":" in note_id:  # some notes changed (events.py), here or in another process
            self.hub.events.heard(note_id)
            return
        if addr[1] == self.own:
            return
        if note_id in self.hub.rooms:
            self.hub.poke(note_id)


async def _listen_for_wakes(hub):
    """Changes logged by other processes (gunicorn, other live workers) wake this one through UDP."""
    try:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _WakeProtocol(hub), local_addr=("127.0.0.1", 0))
        port = transport.get_extra_info("sockname")[1]
        path = live_wake.register(hub.app, port)
        return transport, path
    except OSError:
        log.warning("live wake-ups unavailable; relying on the regular check", exc_info=True)
        return None, None


_chain = {}


async def _ordered(conn, tasks, coro):
    prev = _chain.get(conn)
    me = asyncio.current_task()
    _chain[conn] = me
    try:
        if prev is not None and not prev.done():
            await asyncio.gather(prev, return_exceptions=True)
        await coro
    finally:
        if _chain.get(conn) is me:
            del _chain[conn]


async def _close(ws, code):
    try:
        await ws.close(code=code)
    except Exception:  # noqa: BLE001
        pass
