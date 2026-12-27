"""Full-text search index for notes (SQLite FTS5, trigram tokenizer).

notes_fts indexes each note's title, content, labels and OCR text, keyed by the notes table's rowid, and
triggers keep it current. The trigram tokenizer matches any substring of 3 or more characters, case
insensitively, so search finds exactly what the old LIKE '%term%' scan found, without reading every note.

The index is derived data, not part of the Alembic schema: ensure_search_index() (run by `flask search-index`
on every start, after `flask db upgrade heads`) creates it, and rebuilds it whenever its triggers are missing or it
no longer matches the notes table. That covers batch migrations, which recreate the notes table (dropping its
triggers and renumbering rowids), and databases restored from a backup. Other databases (Postgres) and
databases without the index fall back to LIKE in services.notes.filter_notes.
"""
import json
import logging
import re
import time
import unicodedata
from itertools import product

from sqlalchemy import func, or_, text

from .extensions import db

log = logging.getLogger(__name__)

TABLE = "notes_fts"
MIN_TERM = 3  # trigram needs 3 characters; shorter terms use LIKE

_CREATE = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {TABLE} USING fts5("
    "title, content, tags, ocr_text, content='notes', content_rowid='rowid', tokenize='trigram')"
)
_COLS = "title, content, tags, ocr_text"
_TRIGGERS = {
    "notes_fts_ai": f"""CREATE TRIGGER IF NOT EXISTS notes_fts_ai AFTER INSERT ON notes BEGIN
        INSERT INTO {TABLE}(rowid, {_COLS}) VALUES (new.rowid, new.title, new.content, new.tags, new.ocr_text);
    END""",
    "notes_fts_ad": f"""CREATE TRIGGER IF NOT EXISTS notes_fts_ad AFTER DELETE ON notes BEGIN
        INSERT INTO {TABLE}({TABLE}, rowid, {_COLS})
        VALUES ('delete', old.rowid, old.title, old.content, old.tags, old.ocr_text);
    END""",
    # Only text changes touch the index; flag, reminder and sync-time updates skip it.
    "notes_fts_au": f"""CREATE TRIGGER IF NOT EXISTS notes_fts_au AFTER UPDATE OF {_COLS} ON notes BEGIN
        INSERT INTO {TABLE}({TABLE}, rowid, {_COLS})
        VALUES ('delete', old.rowid, old.title, old.content, old.tags, old.ocr_text);
        INSERT INTO {TABLE}(rowid, {_COLS}) VALUES (new.rowid, new.title, new.content, new.tags, new.ocr_text);
    END""",
}

_ready = {}  # engine url -> (has index, checked at)
_RECHECK_SECONDS = 60


def _is_sqlite():
    return db.engine.url.drivername.startswith("sqlite")


def ensure_search_index(check=True):
    """Create the index and its triggers if missing; rebuild it if anything was missing or it is out of date.
    Returns "created", "rebuilt" or "ok" (or "skipped" for databases other than SQLite)."""
    if not _is_sqlite():
        return "skipped"
    with db.engine.begin() as conn:
        names = {r[0] for r in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE name = ? OR (type = 'trigger' AND name LIKE 'notes_fts_%')",
            (TABLE,))}
        had_table = TABLE in names
        missing = [n for n in _TRIGGERS if n not in names]
        conn.exec_driver_sql(_CREATE)
        for name in missing:
            conn.exec_driver_sql(_TRIGGERS[name])
        stale = not had_table or bool(missing)
        if not stale and check:
            try:
                conn.exec_driver_sql(f"INSERT INTO {TABLE}({TABLE}, rank) VALUES ('integrity-check', 1)")
            except Exception:  # noqa: BLE001 - sqlite reports a corrupt/out-of-date index as an error
                stale = True
        if stale:
            conn.exec_driver_sql(f"INSERT INTO {TABLE}({TABLE}) VALUES ('rebuild')")
    _ready.pop(str(db.engine.url), None)
    result = "created" if not had_table else ("rebuilt" if stale else "ok")
    if result != "ok":
        log.info("search index %s", result)
    return result


def available():
    """True when notes_fts exists (checked at most once a minute while it doesn't)."""
    if not _is_sqlite():
        return False
    key = str(db.engine.url)
    has, at = _ready.get(key, (None, 0.0))
    if has or (has is False and time.monotonic() - at < _RECHECK_SECONDS):
        return bool(has)
    has = db.session.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :n"),
                             {"n": TABLE}).first() is not None
    _ready[key] = (has, time.monotonic())
    return has


def as_stored(term):
    """term as it reads in a stored list of labels (models.tags_text), where a quote is \\" and a backslash \\\\."""
    return json.dumps(term, ensure_ascii=False)[1:-1]


def _quoted(term):
    return '"' + term.replace('"', '""') + '"'


_WIDE = {c: c + 0xFEE0 for c in range(0x21, 0x7F)}  # 9 and A to ９ and Ａ


def widths(term):
    """term, and what it is with its letters, digits and signs all narrow and all wide: Japanese and Chinese keyboards write
    both, so someone who types 午前９時 finds 午前9時, and the other way round. (Texts are indexed as they are written, so
    one that mixes the two is found only the way it is written.)"""
    narrow = unicodedata.normalize("NFKC", term)
    return list(dict.fromkeys((term, narrow, narrow.translate(_WIDE))))


_ESCAPED = set("\\`*_[<&~$|(!@:")
MAX_ESCAPED = 5


def as_written(term):
    """term, and the ways the editor may have written it: it puts a backslash before a character that would mean
    something in Markdown, and someone who reads 3*4 looks for that and not for 3\\*4. Not every * needs one, so any may
    have it or not (in a term with many of them: all or none). Before the first character it makes no difference: \\$5
    has $5 in it."""
    spots = [i for i, c in enumerate(term) if i and (
        c in _ESCAPED or (c in ".)" and (term[:i].isdigit() or term[i - 1] in "wW")))]  # 1\\. and www\\.
    ways = product(("", "\\"), repeat=len(spots)) if len(spots) <= MAX_ESCAPED else \
        ([sign] * len(spots) for sign in ("", "\\"))
    for way in ways:
        before = dict(zip(spots, way))
        yield "".join(before.get(i, "") + c for i, c in enumerate(term))


def match_expr(terms):
    """An FTS5 MATCH expression requiring every term (each a quoted string, so punctuation is literal)."""
    def one(term):
        ways = [_quoted(s) for w in widths(term) for s in as_written(w)]
        if as_stored(term) != term:
            ways.append(f"tags : {_quoted(as_stored(term))}")
        return ways[0] if len(ways) == 1 else f"({' OR '.join(ways)})"
    return " AND ".join(map(one, terms))


def matching_rowids(terms):
    """Subquery of notes rowids whose indexed text contains every term (all terms MIN_TERM+ characters)."""
    from sqlalchemy import column
    return (text(f"SELECT rowid FROM {TABLE} WHERE {TABLE} MATCH :fts_expr")
            .bindparams(fts_expr=match_expr(terms)).columns(column("rowid")))


def contains(col, term):
    """SQL: col has term somewhere in it, whatever the case.

    LIKE by itself ignores the case of A-Z. Other letters that have one (é, я) are looked for both ways, since lower()
    asks Python for every row (app/extensions.py), ten times slower on whole notes. Only a term with many of them, a
    Russian title for example, takes lower()."""
    cased = [not c.isascii() and c.lower() != c.upper() for c in term]
    if sum(cased) > 2:
        col, term, cased = func.lower(col), term.lower(), [False] * len(term)
    spellings = product(*((c.lower(), c.upper()) if two else (c,) for c, two in zip(term, cased)))
    return or_(*(col.like("%" + re.sub(r"([\\%_])", r"\\\1", "".join(s)) + "%", escape="\\") for s in spellings))


def text_contains(col, term):
    """The same for a column with the text of notes: also where the editor wrote the term with backslashes."""
    return or_(*(contains(col, s) for s in as_written(term)))
