"""Wake-ups between the processes that serve live editing.

Live updates are stored in SQLite, and each live-server process (live_server/) checks it a few times a
second for changes made elsewhere. To push a change at once instead, the process that logged it sends a
tiny UDP datagram (the note id) on 127.0.0.1 to every live-server process; they then check just that
note. Each live-server process registers its port as a file in LIVE_WAKE_DIR. Best effort: a lost
datagram only means the change goes out at the next regular check.

The same way it says that a note changed at all (note_events.py), for people with the event socket open
(live_server/events.py): "note:<note id>" or, when only one person's side changed or many notes did, "user:<user id>".
"""
import logging
import os
import socket
import time

from flask import current_app

from . import note_events

log = logging.getLogger(__name__)

_sock = None
_ports = ([], 0.0)  # (ports of live-server processes, when read)


def wake_dir(app=None):
    cfg = (app or current_app).config
    return cfg.get("LIVE_WAKE_DIR") or os.path.join(cfg["WORKER_HEARTBEAT_DIR"], "notes-live-wake")


def _listeners(app=None):
    global _ports
    ports, at = _ports
    if time.monotonic() - at < 2:
        return ports
    found = []
    d = wake_dir(app)
    try:
        names = os.listdir(d)
    except OSError:
        names = []
    for name in names:
        try:
            pid, port = (int(x) for x in name.split("-"))
        except ValueError:
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                os.unlink(os.path.join(d, name))  # left by a process that died
            except OSError:
                pass
            continue
        except PermissionError:
            pass
        found.append(port)
    _ports = (found, time.monotonic())
    return found


def _sender():
    global _sock
    if _sock is None:
        _sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _sock.setblocking(False)
        _sock.bind(("127.0.0.1", 0))
    return _sock


def own_sender_port():
    """The port this process sends wake-ups from; a live-server process ignores its own."""
    return _sender().getsockname()[1]


# More changed notes than this in one go (an import, a renamed label): name the people instead of the notes.
MANY_NOTES = 20


@note_events.after_commit
def notes_changed(changes):
    if not _listeners():
        return
    if len(changes) > MANY_NOTES:
        messages = {f"user:{c.user_id or c.owner_id}" for c in changes}
    else:
        messages = {f"note:{c.note_id}" if c.user_id is None else f"user:{c.user_id}" for c in changes}
    for m in messages:
        notify(m)


def notify(note_id, app=None):
    """Tell every live-server process that this note's live document changed (or one of the messages above)."""
    ports = _listeners(app)
    if not ports:
        return
    try:
        sock = _sender()
        data = note_id.encode()[:64]
        for port in ports:
            try:
                sock.sendto(data, ("127.0.0.1", port))
            except OSError:
                pass
    except OSError:
        log.debug("live wake failed", exc_info=True)


def register(app, port):
    """Record this process as a listener on `port` (a live-server process calls this at start)."""
    global _ports
    _ports = ([], 0.0)
    d = wake_dir(app)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{os.getpid()}-{port}")
    open(path, "w").close()
    return path
