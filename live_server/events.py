"""The event socket: tells an open app that some of its notes changed, so it syncs now instead of at its next minute.

The web app opens it while something on screen needs to know at once (a custom module with the "events" permission).
It says only that something changed; what changed comes through the app's ordinary sync.

  client -> {"type": "auth", "token": "<login token>"}   first, within AUTH_TIMEOUT
  server -> {"type": "ready"}, then {"type": "changed"} whenever notes this person can see change, whoever and
            whatever changed them (at most one every GATHER seconds)
  client -> {"type": "ping"}  server -> {"type": "pong"}
Close codes: 4400 bad message, 4401 not signed in (or token revoked).

The changes arrive as wake-ups from the process that saved them (app/live_wake.py notes_changed).
"""
import asyncio
import json
import logging

from app.extensions import db
from app.models import Note, NoteCollaborator, User

log = logging.getLogger("live_server")

GATHER = 0.15      # seconds to gather changes before telling anyone
CHECK_EVERY = 60   # seconds between checks that everyone connected is still signed in


class EventHub:
    def __init__(self, run_db):
        self.run_db = run_db
        self.people = {}  # user id -> {socket: token version}
        self.notes, self.users = set(), set()
        self.wake = asyncio.Event()

    def add(self, ws, user):
        self.people.setdefault(user.id, {})[ws] = user.token_version or 0

    def remove(self, ws, user_id):
        mine = self.people.get(user_id, {})
        mine.pop(ws, None)
        if not mine:
            self.people.pop(user_id, None)

    def heard(self, message):
        """A wake-up: "note:<id>" or "user:<id>"."""
        if not self.people:
            return
        kind, _, value = message.partition(":")
        if kind == "note":
            self.notes.add(value)
        elif value.isdigit():
            self.users.add(int(value))
        self.wake.set()

    async def loop(self):
        check_at = asyncio.get_running_loop().time() + CHECK_EVERY
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), CHECK_EVERY)
                await asyncio.sleep(GATHER)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            notes, self.notes, users, self.users = self.notes, set(), self.users, set()
            try:
                if self.people and (notes or users):
                    if notes:
                        users |= await self.run_db(_viewers, notes, set(self.people))
                    for uid in users:
                        for ws in list(self.people.get(uid, ())):
                            await _send(ws, {"type": "changed"})
                if asyncio.get_running_loop().time() >= check_at:
                    check_at = asyncio.get_running_loop().time() + CHECK_EVERY
                    await self.check()
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("event hub failed")

    async def check(self):
        if not self.people:
            return
        versions = await self.run_db(_versions, set(self.people))
        for uid, sockets in list(self.people.items()):
            for ws, version in list(sockets.items()):
                if versions.get(uid) != version:
                    try:
                        await ws.close(code=4401)
                    except Exception:  # noqa: BLE001 - already gone
                        pass


async def _send(ws, msg):
    try:
        await ws.send_text(json.dumps(msg))
    except Exception:  # noqa: BLE001 - the socket went away; its own task cleans up
        pass


def _viewers(note_ids, user_ids):
    """Which of these people can see any of these notes."""
    note_ids = list(note_ids)[:500]
    owners = db.session.query(Note.user_id).filter(Note.id.in_(note_ids))
    others = db.session.query(NoteCollaborator.user_id).filter(NoteCollaborator.note_id.in_(note_ids))
    return {uid for (uid,) in owners.union(others)} & user_ids


def _versions(user_ids):
    return {uid: tv or 0 for uid, tv in db.session.query(User.id, User.token_version)
            .filter(User.id.in_(user_ids), User.is_active.is_(True))}
