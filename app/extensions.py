from flask_cors import CORS
from flask_jwt_extended import JWTManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
migrate = Migrate()
jwt = JWTManager()
cors = CORS()


from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from . import labels, write_queue  # noqa: E402,F401 (write_queue listens to every database connection)


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    if dbapi_conn.__class__.__module__.startswith("sqlite3"):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        # Safe with WAL: a power cut can lose the last commits but never corrupts the database, and each
        # commit no longer waits for a disk sync.
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA cache_size=-16000")  # 16 MB page cache per connection
        cur.execute("PRAGMA mmap_size=134217728")  # read through a 128 MB memory map
        cur.execute("PRAGMA temp_store=MEMORY")
        cur.close()
        # SQLite's own lower() only knows A-Z, so Émile and émile would be two different names. This one asks Python
        # for every row (2,000 whole notes: 48 ms instead of 5), so searches in texts do without (search_index.contains).
        dbapi_conn.create_function("lower", 1, lambda v: v if v is None else str(v).lower(), deterministic=True)
        dbapi_conn.create_function("has_label", 3, labels.stored_has_label, deterministic=True)


def write_lock(*rows):
    """Take the database's write lock now, then read these rows again: what is read from here on can't be changed
    by anyone else before this request commits. For every change worked out from what a note holds (merging a
    text, moving labels): two saves in the same moment would otherwise both start from the same text and the
    second would drop the first. Keep the time to the commit short, everybody's saves wait for it."""
    db.session.flush()  # what this request changed already stays when the rows are read again
    conn = db.session.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    for row in rows:
        db.session.refresh(row)
