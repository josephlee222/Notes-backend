"""One writer at a time in each process, in the order they came.

SQLite lets one connection write. The others don't queue: they look again every so often, so with many threads saving at
once an unlucky one could go on looking until its busy_timeout is over and fail, while later ones got through. Here the
threads of a process wait for each other first, and SQLite only has to share between processes.
"""
import threading

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import Pool

_WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN IMMEDIATE")
_WAIT = 10  # seconds; after that it tries anyway, and SQLite has the last word
_turn = threading.Lock()


@event.listens_for(Engine, "before_cursor_execute")
def _wait_for_turn(conn, cursor, statement, parameters, context, executemany):
    """Before the statement that starts a write transaction."""
    if (conn.dialect.name == "sqlite" and "writing" not in conn.info
            and statement[:20].lstrip().upper().startswith(_WRITES)
            and not conn.connection.driver_connection.in_transaction):
        conn.info["writing"] = _turn.acquire(timeout=_WAIT)


@event.listens_for(Pool, "checkin")
def _done(dbapi_conn, record):
    """A session gives its connection back at every commit and rollback, and at the end of every request."""
    if record.info.pop("writing", False):
        _turn.release()
