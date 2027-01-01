"""Restoring a backup in two steps, so data is never swapped under a running app.

1. `flask restore-backup <archive>` (prepare), while the app runs: checks the archive and lays the restored database,
   uploads and custom modules out in DATA_DIR/restore. Nothing in use changes. ready.json, written last, says that
   everything is there.
2. The next start: before anything opens the database, entrypoint.sh runs `flask restore-swap` (swap), which moves the
   current data to DATA_DIR/before-restore-<time> and the restored data into its place. Then `flask db upgrade heads`
   brings a database from an older version up to date, as on every start.

The swap only renames, and what is done and what isn't can be told from the folders. If the server stops half-way, the
next start finishes it; if a rename fails, the ones before it are undone and the app starts with the data it had. It
doesn't happen while another copy of the app has the database open (an update that starts the new container before it
stops the old one), nor more than MAX_WAIT after it was prepared. Every restored note counts as changed then, so devices
that are signed in fetch it (_announce).

The data from before stays for KEEP_DAYS days (`flask restore-backup --undo` goes back to it); the first good backup
after that removes it (clean_up).
"""
import contextlib
import fcntl
import json
import os
import shutil
import sqlite3
import tarfile
import time
import zlib

from flask import current_app

from .backups import MANIFEST, check_space, db_path, problems
from .models import utcnow

READY = "ready.json"
KEPT_PREFIX = "before-restore-"
KEEP_DAYS = 14
MAX_WAIT = 86400  # a restore prepared longer ago than this was forgotten: later notes would be gone without warning


class RestoreError(Exception):
    """Why a backup can't be restored, for the person at the command line."""


def _folder():
    return os.path.join(current_app.config["DATA_DIR"], "restore")


def _live_paths():
    """{name in the restore folder: where the app keeps it}."""
    c = current_app.config
    return {"notes.db": os.path.abspath(db_path()), "uploads": os.path.abspath(c["UPLOAD_FOLDER"]),
            "modules": os.path.abspath(c["MODULES_DIR"])}


def _kept_folders():
    """The folders with data from before a restore, oldest first."""
    data = current_app.config["DATA_DIR"]
    names = os.listdir(data) if os.path.isdir(data) else []
    return sorted(os.path.join(data, d) for d in names if d.startswith(KEPT_PREFIX))


# ---- Step 1: prepare --------------------------------------------------------------------------------------------------

def prepare(name):
    """Check a backup (a file in BACKUP_DIR, or a path) and lay it out in the restore folder. Returns what
    it holds: {"archive", "notes", "users", "files", "modules", "missing", "kept"}."""
    archive = _find(name)
    cancel()
    folder = _folder()
    os.makedirs(folder)
    # Where an upload may be: with the archive, in the backup store, or still in use (an upload never changes).
    c = current_app.config
    places = [os.path.join(os.path.dirname(archive), "uploads"), os.path.join(c["BACKUP_DIR"], "uploads"),
              c["UPLOAD_FOLDER"]]
    try:
        files, modules = _unpack(archive, folder, places)
        found = _check_database(os.path.join(folder, "notes.db"), archive)
        count, missing = _copy_uploads(folder, files, places, found.pop("sizes"))
        kept = _write_plan({n: os.path.join(folder, n) for n in os.listdir(folder)}, os.path.basename(archive))
        return {**found, "archive": os.path.basename(archive), "files": count, "missing": missing,
                "modules": modules, "kept": kept}
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def prepare_undo():
    """Prepare going back to the data the last restore set aside. Returns the same as prepare."""
    kept = _kept_folders()
    if not kept:
        raise RestoreError("There is no data from before a restore to go back to")
    folder = kept[-1]
    found = _check_database(os.path.join(folder, "notes.db"))
    cancel()
    os.makedirs(_folder())
    new = {n: os.path.join(folder, n) for n in _live_paths() if os.path.exists(os.path.join(folder, n))}
    uploads = _listdir(os.path.join(folder, "uploads"))
    return {"notes": found["notes"], "users": found["users"], "archive": os.path.basename(folder), "missing": [],
            "files": len([f for f in uploads if f != "thumbs"]), "modules": _modules(folder),
            "kept": _write_plan(new, os.path.basename(folder))}


def prepared():
    """The plan of a restore that waits for the next start, or None."""
    try:
        with open(os.path.join(_folder(), READY), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def cancel():
    """Forget a prepared restore. Returns False if there was none."""
    plan = prepared()
    if plan and os.path.isdir(plan["kept"]):  # its swap was cut off: without this the next start finds no database
        _put_back(plan)
    shutil.rmtree(_folder(), ignore_errors=True)
    return plan is not None


def _listdir(path):
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


def _modules(folder):
    """The custom modules in it. (_asked and the like are there for them, and no module.)"""
    return [d for d in _listdir(os.path.join(folder, "modules")) if not d.startswith((".", "_"))]


def _find(name):
    out_dir = current_app.config["BACKUP_DIR"]
    for path in (os.path.join(out_dir, name), name):
        if os.path.isfile(path):
            return os.path.abspath(path)
    raise RestoreError(f"There is no backup {name} in {out_dir} (run `flask restore-backup` to list them)")


def _unpack(archive, folder, places):
    """Unpack the database and the modules. Returns the uploads the backup lists, and its modules' ids."""
    base = os.path.basename(archive)
    try:
        with tarfile.open(archive) as tar:
            # uploads/: archives from before the uploads had a store of their own.
            members = [m for m in tar if m.name == "notes.db" or m.name.startswith(("modules/", "uploads/"))]
            names = tar.getnames()
            if "notes.db" not in names:
                raise RestoreError(f"{base} isn't a backup of Notes: it has no notes.db")
            files = tar.extractfile(MANIFEST).read().decode().split() if MANIFEST in names else []
            uploads = sum(max((os.path.getsize(p) for p in _copies(f, places)), default=0) for f in files)
            check_space(folder, sum(m.size for m in members) + uploads, "restoring this backup")
            tar.extractall(folder, members=members, filter="data")
    except (tarfile.TarError, EOFError, zlib.error, OSError) as e:
        raise RestoreError(f"{base} can't be unpacked: {e}") from e
    except RuntimeError as e:  # not enough space
        raise RestoreError(str(e)) from e
    return files, _modules(folder)


def _copies(name, places):
    return [p for p in (os.path.join(place, name) for place in places) if os.path.isfile(p)]


def _known_revisions():
    from alembic.script import ScriptDirectory

    config = current_app.extensions["migrate"].migrate.get_config()
    return {r.revision for r in ScriptDirectory.from_config(config).walk_revisions()}


def _check_database(path, archive=None):
    """Check the unpacked database: whole, and not from a newer version of the app (an older one is upgraded at the
    next start). Returns {"notes", "users", "sizes": {upload: bytes}}."""
    con = sqlite3.connect(path)
    try:
        bad = problems(con, "integrity_check")
        if bad:
            raise RestoreError(f"The database in this backup is damaged: {'; '.join(bad[:3])}")
        newer = {r[0] for r in con.execute("SELECT version_num FROM alembic_version")} - _known_revisions()
        if newer:
            raise RestoreError("This backup was made by a newer version of Notes than this one (database version "
                               f"{', '.join(sorted(newer))}). Update the server first, then restore it")
        if archive:
            # The snapshot was taken while its own backup was running; it finished, or it wouldn't be here.
            con.execute("UPDATE backup_runs SET status = 'success', finished_at = created_at, location = ?, size = ? "
                        "WHERE status = 'running'", (archive, os.path.getsize(archive)))
            con.commit()
        con.execute("PRAGMA journal_mode=DELETE")  # one file, with no -wal beside it (the app turns WAL on again)
        return {
            "notes": con.execute("SELECT count(*) FROM notes WHERE deleted_at IS NULL").fetchone()[0],
            "users": con.execute("SELECT count(*) FROM users").fetchone()[0],
            "sizes": dict(con.execute("SELECT filename, size FROM images")),
        }
    except sqlite3.DatabaseError as e:
        raise RestoreError(f"The database in this backup can't be read: {e}") from e
    finally:
        con.close()


def _copy_uploads(folder, files, places, sizes):
    """Copy the listed uploads into the restore folder, each from the first place that has it whole. Returns how many
    are there, and the names of those that are missing or cut off everywhere."""
    out = os.path.join(folder, "uploads")
    os.makedirs(out, exist_ok=True)
    missing = []
    for f in files:
        copies = _copies(f, places)
        whole = [p for p in copies if os.path.getsize(p) == (sizes.get(f) or os.path.getsize(p))]
        if not whole:
            missing.append(f)
        if copies:
            shutil.copy2((whole or copies)[0], os.path.join(out, f))
    return len(os.listdir(out)), missing


def _write_plan(new, source):
    """Write ready.json: what the swap moves where. new: {name: the path of its restored data}; anything that isn't in
    it stays as it is (the modules, for a backup from before they were included)."""
    data = os.path.abspath(current_app.config["DATA_DIR"])
    live = _live_paths()
    for path in live.values():
        if os.path.ismount(path) or os.stat(os.path.dirname(path)).st_dev != os.stat(data).st_dev:
            raise RestoreError(f"{path} is on another disk than {data}, so it can't be swapped in one go. Restore this "
                               "backup by hand (see the README)")
    kept = os.path.join(data, KEPT_PREFIX + utcnow().strftime("%Y%m%d-%H%M%S"))
    plan = {"source": source, "kept": kept,
            "moves": [[os.path.abspath(new[n]), live[n]] for n in live if n in new]}
    ready = os.path.join(_folder(), READY)
    with open(ready + ".part", "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=1)
    os.sync()  # everything the plan names is on the disk before the plan is
    os.replace(ready + ".part", ready)
    return kept


# ---- Step 2: swap -----------------------------------------------------------------------------------------------------

def swap():
    """Put the prepared data in the place of the current data. Returns the plan, with "error" set if that didn't happen
    and the current data is as it was; None if nothing was prepared."""
    plan = prepared()
    if plan is None:
        return None
    ready = os.path.join(_folder(), READY)
    if not os.path.isdir(plan["kept"]):  # else: go on with the swap that was cut off
        if time.time() - os.path.getmtime(ready) > MAX_WAIT:
            cancel()
            return {**plan, "error": "It was prepared more than a day ago, so it has been dropped. Prepare it again if "
                                     "you still want it."}
        if _in_use(db_path()):
            return {**plan, "error": "Another copy of the app still has the database open. Stop the app completely, "
                                     "then start it."}
        os.makedirs(plan["kept"])
    try:
        for new, live in plan["moves"]:
            if live == os.path.abspath(db_path()) and os.path.exists(new):
                _announce(new)
            _move_in(new, live, plan["kept"])
    except OSError as e:
        _put_back(plan)
        os.rename(ready, ready + ".failed")
        return {**plan, "error": f"A file could not be moved, so everything was put back ({e})."}
    os.sync()
    os.remove(ready)
    shutil.rmtree(_folder(), ignore_errors=True)
    for new, _live in plan["moves"]:
        with contextlib.suppress(OSError):
            os.rmdir(os.path.dirname(new))  # after an undo: the before-restore folder it emptied
    return plan


def _announce(path):
    """Mark every note in a restored database as changed now. Without it a signed-in device keeps its copy from after the
    backup, and the next edit there puts that copy in the place of the restored note. Live editing starts over too: an
    open editor would go on with changes the restored sessions never had. So does the count of days that files have been
    unused (file_uses.py): devices may have notes with them that are newer than the backup."""
    now = utcnow().isoformat(" ", "microseconds")
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as con:
        for sql in (f"UPDATE notes SET synced_at = '{now}'", "DELETE FROM note_live_updates", "DELETE FROM note_live_docs",
                    "UPDATE images SET orphaned_at = NULL"):
            with contextlib.suppress(sqlite3.Error):  # an old backup may not have all of them; never worth no start
                con.execute(sql)


def _in_use(path):
    """True if another process has the database open. Its files can't be moved then: SQLite keeps writing to them, and
    on closing removes the -wal file by its name, which would be the restored database's."""
    if not os.path.exists(path):
        return False
    with open(path, "r+b") as f:
        try:
            # The bytes every open connection holds a shared lock on (SHARED_FIRST and SHARED_SIZE in SQLite's os.h).
            # Asking for them changes nothing in the file, and works for a damaged database too.
            fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)
            return False
        except OSError:
            return True


# A database's -wal and -shm files belong to it: left behind, SQLite would replay the old -wal into the new database.
SUFFIXES = ("-wal", "-shm", "")


def _move_in(new, live, kept):
    """Set live aside in kept and put new in its place. Steps done before the server stopped are skipped."""
    if not os.path.exists(new):
        return  # already in place
    for suffix in SUFFIXES:
        aside = os.path.join(kept, os.path.basename(live) + suffix)
        if os.path.exists(live + suffix) and not os.path.exists(aside):
            os.rename(live + suffix, aside)
    os.rename(new, live)


def _put_back(plan):
    """Undo the moves of a swap that didn't get to its end."""
    for new, live in reversed(plan["moves"]):
        _move_back(new, live, plan["kept"])
    with contextlib.suppress(OSError):
        os.rmdir(plan["kept"])


def _move_back(new, live, kept):
    if os.path.exists(live) and not os.path.exists(new):
        os.rename(live, new)
    for suffix in reversed(SUFFIXES):
        aside = os.path.join(kept, os.path.basename(live) + suffix)
        if os.path.exists(aside):
            os.rename(aside, live + suffix)


def clean_up():
    """Remove data from before a restore that is more than KEEP_DAYS old, and a prepared restore that was forgotten or
    only half made. Called after a good backup."""
    for folder, seconds in [*((f, KEEP_DAYS * 86400) for f in _kept_folders()), (_folder(), MAX_WAIT)]:
        if os.path.isdir(folder) and time.time() - os.path.getmtime(folder) > seconds:
            shutil.rmtree(folder, ignore_errors=True)
