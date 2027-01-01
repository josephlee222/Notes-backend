"""Nightly backups of the SQLite database, the uploads folder and the installed custom modules.

Each backup is a small .tar.gz holding a consistent SQLite snapshot (via the sqlite3 backup API, checked with
PRAGMA quick_check), the files of the custom modules in modules/ (and the zips that wait for an admin to install them), and
a manifest of the upload files that existed at that moment. Uploads are immutable (unique names), so they are copied once
into a shared BACKUP_DIR/uploads/ store instead of into every archive. The newest BACKUP_KEEP archives are kept, and the
last one of each of the newest BACKUP_KEEP days; stored uploads that no kept manifest references are pruned. With
BACKUP_S3_* configured the same layout is mirrored to the bucket.

A nightly backup that failed, or that was missed because the server was down, is made up for (_nightly_due).

Restore: `flask restore-backup <archive>` and a restart (restore.py). By hand, with the app stopped: delete notes.db,
notes.db-wal and notes.db-shm in /data first (SQLite would replay the old -wal into the restored database and
damage it), then extract the archive's notes.db and modules/ into /data and copy the files listed in
uploads-manifest.txt from the uploads store to /data/uploads.
"""
import contextlib
import shutil
import io
import logging
import os
import sqlite3
import tarfile
import tempfile
import time
import zlib
from datetime import timedelta

from flask import Blueprint, current_app, jsonify

from .extensions import db
from .models import BackupRun, ModulePackage, User, iso, utcnow
from .modules.custom import asked
from .utils import APIError, admin_required

bp = Blueprint("backups", __name__, url_prefix="/api/admin/backups")
log = logging.getLogger(__name__)
PREFIX = "notes-backup-"
TMP_PREFIX = "tmp-"
RETRY_AFTER = timedelta(minutes=30)
MAX_TRIES = 6  # a night: the planned run and five more
OVERDUE_AFTER = timedelta(hours=36)
SPARE_BYTES = 20 * 1024 * 1024  # free space to leave beyond what a backup or a restore needs


def s3_enabled():
    c = current_app.config
    return bool(c["BACKUP_S3_BUCKET"] and c["BACKUP_S3_ACCESS_KEY"] and c["BACKUP_S3_SECRET_KEY"])


def destination():
    if s3_enabled():
        c = current_app.config
        return f"s3://{c['BACKUP_S3_BUCKET']}/{c['BACKUP_S3_PREFIX']}"
    return "local"


def _s3():
    import boto3

    c = current_app.config
    return boto3.client(
        "s3", endpoint_url=c["BACKUP_S3_ENDPOINT"] or None, region_name=c["BACKUP_S3_REGION"] or None,
        aws_access_key_id=c["BACKUP_S3_ACCESS_KEY"], aws_secret_access_key=c["BACKUP_S3_SECRET_KEY"],
    )


def db_path():
    uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
    if not uri.startswith("sqlite:///"):
        raise RuntimeError("Backups only support SQLite databases")
    return uri[len("sqlite:///"):]


MANIFEST = "uploads-manifest.txt"


def _upload_files():
    folder = current_app.config["UPLOAD_FOLDER"]
    if not os.path.isdir(folder):
        return []
    # .part: an upload still being written (utils.write_upload).
    return sorted(f for f in os.listdir(folder)
                  if not f.endswith(".part") and os.path.isfile(os.path.join(folder, f)))


def _size(path):
    """The file's size, or None if it isn't there."""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _new_uploads(out_dir, files):
    """{file: size} of the uploads the store doesn't have, or has shorter (cut off by an older version). One that is
    shorter here lost its end since: the copy in the store is the good one."""
    src, store = current_app.config["UPLOAD_FOLDER"], os.path.join(out_dir, "uploads")
    stored = {f: _size(os.path.join(store, f)) for f in files}
    sizes = {f: _size(os.path.join(src, f)) for f in files}
    return {f: n for f, n in sizes.items() if n is not None and (stored[f] is None or stored[f] < n)}


def sync_uploads(out_dir, files):
    """Copy new upload files into the store. Returns the files now in it, and the number of bytes copied."""
    src = current_app.config["UPLOAD_FOLDER"]
    store = os.path.join(out_dir, "uploads")
    os.makedirs(store, exist_ok=True)
    copied = 0
    for f in _new_uploads(out_dir, files):
        dst = os.path.join(store, f)
        try:
            shutil.copy2(os.path.join(src, f), dst + ".partial")
        except FileNotFoundError:
            continue  # deleted since it was listed
        os.replace(dst + ".partial", dst)
        copied += os.path.getsize(dst)
    return [f for f in files if os.path.exists(os.path.join(store, f))], copied


def check_space(folder, need, what):
    """Refuse to start something that would fill the disk half-way."""
    free, need = shutil.disk_usage(folder).free, need + SPARE_BYTES
    if free < need:
        raise RuntimeError(f"Not enough disk space for {what}: it needs {need / 1e6:.0f} MB and {free / 1e6:.0f} MB "
                           "is free")


def _space_needed(out_dir):
    """What a backup writes at most: the snapshot, the archive (no larger than what goes in) and new uploads."""
    data = sum(_size(db_path() + suffix) or 0 for suffix in ("", "-wal"))
    data += (db.session.query(db.func.sum(ModulePackage.size)).scalar() or 0) + asked.waiting_bytes()
    return 2 * data + sum(_new_uploads(out_dir, _upload_files()).values())


def problems(con, check="quick_check"):
    """What SQLite finds wrong with a database: a list of messages, empty when it is fine. The search index doesn't
    count: it is made from the notes, and `flask search-index` rebuilds a bad one at every start."""
    rows = [" ".join(r[0].split()) for r in con.execute(f"PRAGMA {check}(20)")]
    return [r for r in rows if r != "ok" and "notes_fts" not in r]


def _snapshot(path):
    """Copy the live database to path and check the copy. Returns the custom modules in it, [(id, version)], and the ids
    of the requests for one that wait."""
    src = sqlite3.connect(db_path())
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
        bad = problems(dst)
        if bad:
            raise RuntimeError(f"The database is damaged: {'; '.join(bad)}"[:500])
        return (dst.execute("SELECT module_id, version FROM module_packages").fetchall(),
                [i for (i,) in dst.execute("SELECT id FROM module_asks WHERE state = 'waiting'")])
    finally:
        dst.close()
        src.close()


def create_archive(out_dir):
    """Make one backup in out_dir. Returns the archive's path, the uploads it lists and the bytes copied for them."""
    from .modules.custom import package_dir

    name = f"{PREFIX}{utcnow().strftime('%Y%m%d-%H%M%S')}.tar.gz"
    archive = os.path.join(out_dir, name)
    with tempfile.TemporaryDirectory(prefix=TMP_PREFIX, dir=out_dir) as tmp:
        snap = os.path.join(tmp, "notes.db")
        packages, asks = _snapshot(snap)
        # Listed after the snapshot, so a file uploaded in between is there for the note that shows it.
        files, copied = sync_uploads(out_dir, _upload_files())
        with tarfile.open(os.path.join(tmp, name), "w:gz") as tar:
            tar.add(snap, arcname="notes.db")
            for module_id, version in packages:
                if os.path.isdir(package_dir(module_id, version)):
                    tar.add(package_dir(module_id, version), arcname=f"modules/{module_id}/{version}")
            for ask in asks:
                with contextlib.suppress(FileNotFoundError):  # decided or taken back since
                    tar.add(asked.zip_path(ask), arcname=f"modules/_asked/{ask}.zip")
            data = ("\n".join(files) + "\n").encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        os.replace(os.path.join(tmp, name), archive)
    return archive, files, copied


def _clear_leftovers(out_dir):
    """Remove what a backup or an upload left half-done when the server stopped. Only one backup runs at a time."""
    for name in os.listdir(out_dir):
        if name.startswith(TMP_PREFIX):
            shutil.rmtree(os.path.join(out_dir, name), ignore_errors=True)
        elif name.endswith(".partial"):  # from before archives were made in a folder of their own
            os.remove(os.path.join(out_dir, name))
    folder = current_app.config["UPLOAD_FOLDER"]
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        if name.endswith(".part") and time.time() - os.path.getmtime(path) > 86400:
            os.remove(path)


def _read_manifest(archive):
    try:
        with tarfile.open(archive) as tar:
            member = tar.getmember(MANIFEST)
            return set(tar.extractfile(member).read().decode().split())
    except KeyError:
        return None  # old-style archive with uploads inside: references nothing in the store
    except (OSError, tarfile.TarError, EOFError, zlib.error):  # a damaged one must not stop new backups
        return set()


def archives(out_dir):
    """The names of the backups in out_dir, oldest first."""
    if not os.path.isdir(out_dir):
        return []
    return sorted(f for f in os.listdir(out_dir) if f.startswith(PREFIX) and f.endswith(".tar.gz"))


def _outdated(names, keep):
    """The archives to delete: all but the newest `keep` and the last one of each of the newest `keep` days, so many
    manual backups on one day don't push out the nights before."""
    if keep <= 0:
        return []
    names = sorted(names)
    last_of_day = {name[:len(PREFIX) + 8]: name for name in names}
    kept = {*names[-keep:], *list(last_of_day.values())[-keep:]}
    return [name for name in names if name not in kept]


def _prune_local(out_dir, keep):
    for f in _outdated(archives(out_dir), keep):
        os.remove(os.path.join(out_dir, f))
    store = os.path.join(out_dir, "uploads")
    if not os.path.isdir(store):
        return
    referenced = _referenced(out_dir)
    for f in os.listdir(store):
        if f not in referenced:
            os.remove(os.path.join(store, f))


def _referenced(out_dir):
    """The stored uploads the archives in out_dir list."""
    return set().union(*(_read_manifest(os.path.join(out_dir, f)) or () for f in archives(out_dir)))


def _s3_files(client, prefix):
    """{file name after prefix: size} of the bucket's files under it."""
    c = current_app.config
    found, token = {}, None
    while True:
        kw = {"Bucket": c["BACKUP_S3_BUCKET"], "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = client.list_objects_v2(**kw)
        found.update({o["Key"][len(prefix):]: o.get("Size") for o in resp.get("Contents", [])})
        if not resp.get("IsTruncated"):
            return found
        token = resp.get("NextContinuationToken")


def _s3_sync(client, archive, files, out_dir):
    c = current_app.config
    bucket, prefix = c["BACKUP_S3_BUCKET"], c["BACKUP_S3_PREFIX"]
    have = _s3_files(client, prefix + "uploads/")
    for f in files:
        path = os.path.join(out_dir, "uploads", f)
        if have.get(f, -1) != os.path.getsize(path):
            client.upload_file(path, bucket, f"{prefix}uploads/{f}")
    key = prefix + os.path.basename(archive)
    client.upload_file(archive, bucket, key)
    names = [PREFIX + rest for rest in _s3_files(client, prefix + PREFIX) if rest.endswith(".tar.gz")]
    old = _outdated(names, c["BACKUP_KEEP"])
    for name in old:
        client.delete_object(Bucket=bucket, Key=prefix + name)
    # Which uploads the bucket's archives need is read from their copies here. A new server doesn't have those yet
    # (its bucket may be all that is left of the old one), so nothing is removed until it has them all.
    if set(names) - set(old) <= set(archives(out_dir)):
        for f in set(have) - _referenced(out_dir) - set(files):
            client.delete_object(Bucket=bucket, Key=f"{prefix}uploads/{f}")
    return f"s3://{bucket}/{key}"


def run_backup(run):
    """Execute a BackupRun row (already committed as queued)."""
    from . import restore

    c = current_app.config
    out_dir = c["BACKUP_DIR"]
    run.status = "running"
    run.destination = destination()
    db.session.commit()
    try:
        os.makedirs(out_dir, exist_ok=True)
        _clear_leftovers(out_dir)
        check_space(out_dir, _space_needed(out_dir), "a backup")
        archive, files, copied = create_archive(out_dir)
        run.size = os.path.getsize(archive) + copied
        run.location = archive
        _prune_local(out_dir, c["BACKUP_KEEP"])
        if s3_enabled():
            run.location = _s3_sync(_s3(), archive, files, out_dir)
        restore.clean_up()
        run.status = "success"
        run.error = None
    except Exception as e:  # noqa: BLE001
        log.exception("Backup failed")
        run.status = "failed"
        run.error = str(e)[:2000]
    run.finished_at = utcnow()
    db.session.commit()
    return run


def _fail_interrupted():
    """Close the runs a restart cut off, which would show as running (and block "Back up now") for ever. This process
    is the only one that makes backups, one at a time, so none is running now."""
    for run in BackupRun.query.filter_by(status="running"):
        run.status, run.finished_at = "failed", utcnow()
        run.error = "The server restarted during this backup"
    db.session.commit()


def last_planned(now):
    """When a nightly backup was last planned for (it may not have been made)."""
    planned = now.replace(hour=current_app.config["BACKUP_HOUR_UTC"], minute=0, second=0, microsecond=0)
    return planned if planned <= now else planned - timedelta(days=1)


def _nightly_due(now):
    """True when there is no good nightly backup since its last planned time: it is that time, or the server was down
    then. A failed one is tried again after half an hour, up to MAX_TRIES times a night."""
    tries = (BackupRun.query.filter(BackupRun.trigger == "schedule", BackupRun.created_at >= last_planned(now))
             .order_by(BackupRun.created_at.desc()).all())
    if not tries:
        return True
    return (all(r.status == "failed" for r in tries) and len(tries) < MAX_TRIES
            and now - tries[0].created_at >= RETRY_AFTER)


def maybe_run_backups(now=None):
    """Called by the slow worker: run queued manual backups and the nightly one. Returns how many ran."""
    now = now or utcnow()
    _fail_interrupted()
    queued = BackupRun.query.filter_by(status="queued").order_by(BackupRun.created_at).all()
    for run in queued:
        run_backup(run)
    if not current_app.config["BACKUP_ENABLED"] or not _nightly_due(now):
        return len(queued)
    run = BackupRun(status="queued", trigger="schedule", created_at=now)
    db.session.add(run)
    db.session.commit()
    run_backup(run)
    return len(queued) + 1


def _overdue(last_success):
    """True when automatic backups are on and there hasn't been a good one for OVERDUE_AFTER."""
    if not current_app.config["BACKUP_ENABLED"]:
        return False
    since = last_success.finished_at if last_success else db.session.query(db.func.min(User.created_at)).scalar()
    return utcnow() - since > OVERDUE_AFTER


def _schedule_text():
    c = current_app.config
    return f"Daily at {c['BACKUP_HOUR_UTC']:02d}:00 UTC" if c["BACKUP_ENABLED"] else "Disabled"


@bp.get("")
@admin_required
def status(admin):
    c = current_app.config
    runs = BackupRun.query.order_by(BackupRun.created_at.desc()).limit(30).all()
    last = next((r for r in runs if r.status in ("success", "failed")), None)
    last_success = BackupRun.query.filter_by(status="success").order_by(BackupRun.created_at.desc()).first()
    pending = next((r for r in runs if r.status in ("queued", "running")), None)
    out_dir = c["BACKUP_DIR"]
    # A backup running now may move or remove files meanwhile.
    disk = sum(_size(os.path.join(root, f)) or 0 for root, _dirs, fs in os.walk(out_dir) for f in fs)
    return jsonify({
        "disk_used": disk,
        "archives": len(archives(out_dir)),
        "enabled": c["BACKUP_ENABLED"],
        "destination": destination(),
        "off_server": s3_enabled(),
        "schedule": _schedule_text(),
        "hour_utc": c["BACKUP_HOUR_UTC"],
        "keep": c["BACKUP_KEEP"],
        "last": last.to_dict() if last else None,
        "last_success_at": iso(last_success.finished_at) if last_success else None,
        "overdue": _overdue(last_success),
        "pending": pending.to_dict() if pending else None,
        "history": [r.to_dict() for r in runs],
    })


@bp.post("/run")
@admin_required
def trigger(admin):
    if BackupRun.query.filter(BackupRun.status.in_(("queued", "running"))).first():
        raise APIError("A backup is already queued or running", 409)
    run = BackupRun(status="queued", trigger="manual")
    db.session.add(run)
    db.session.commit()
    return jsonify(run.to_dict()), 202
