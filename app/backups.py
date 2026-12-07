"""Nightly backups of the SQLite database and uploads folder.

Each backup is a small .tar.gz holding a consistent SQLite snapshot (via the sqlite3 backup API)
and a manifest of the upload files that existed at that moment. Uploads are immutable (unique
names), so they are copied once into a shared BACKUP_DIR/uploads/ store instead of into every
archive. The newest BACKUP_KEEP archives are kept, and stored uploads that no kept manifest
references are pruned. With BACKUP_S3_* configured the same layout is mirrored to the bucket.

Restore: extract an archive, copy notes.db to /data, and copy the files listed in
uploads-manifest.txt from the uploads store to /data/uploads.
"""
import shutil
import io
import logging
import os
import sqlite3
import tarfile
import tempfile
from datetime import timedelta

from flask import Blueprint, current_app, jsonify

from .extensions import db
from .models import BackupRun, iso, utcnow
from .utils import APIError, admin_required

bp = Blueprint("backups", __name__, url_prefix="/api/admin/backups")
log = logging.getLogger(__name__)
PREFIX = "notes-backup-"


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


def _db_path():
    uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
    if not uri.startswith("sqlite:///"):
        raise RuntimeError("Backups only support SQLite databases")
    return uri[len("sqlite:///"):]


MANIFEST = "uploads-manifest.txt"


def _upload_files():
    folder = current_app.config["UPLOAD_FOLDER"]
    if not os.path.isdir(folder):
        return []
    return sorted(f for f in os.listdir(folder) if os.path.isfile(os.path.join(folder, f)))


def sync_uploads(out_dir, files):
    """Copy upload files not yet in the store. Returns the number of bytes copied."""
    src = current_app.config["UPLOAD_FOLDER"]
    store = os.path.join(out_dir, "uploads")
    os.makedirs(store, exist_ok=True)
    copied = 0
    for f in files:
        dst = os.path.join(store, f)
        if not os.path.exists(dst):
            shutil.copy2(os.path.join(src, f), dst + ".partial")
            os.replace(dst + ".partial", dst)
            copied += os.path.getsize(dst)
    return copied


def create_archive(out_dir, files):
    os.makedirs(out_dir, exist_ok=True)
    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    archive = os.path.join(out_dir, f"{PREFIX}{stamp}.tar.gz")
    with tempfile.TemporaryDirectory() as tmp:
        snap = os.path.join(tmp, "notes.db")
        src = sqlite3.connect(_db_path())
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        partial = archive + ".partial"
        with tarfile.open(partial, "w:gz") as tar:
            tar.add(snap, arcname="notes.db")
            data = ("\n".join(files) + "\n").encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        os.replace(partial, archive)
    return archive


def _read_manifest(archive):
    try:
        with tarfile.open(archive) as tar:
            member = tar.getmember(MANIFEST)
            return set(tar.extractfile(member).read().decode().split())
    except KeyError:
        return None  # old-style archive with uploads inside: references nothing in the store
    except (OSError, tarfile.TarError):
        return set()


def _prune_local(out_dir, keep):
    files = sorted(f for f in os.listdir(out_dir) if f.startswith(PREFIX) and f.endswith(".tar.gz"))
    for f in files[:-keep] if keep > 0 else []:
        os.remove(os.path.join(out_dir, f))
    store = os.path.join(out_dir, "uploads")
    if not os.path.isdir(store):
        return
    referenced = set()
    for f in sorted(os.listdir(out_dir)):
        if f.startswith(PREFIX) and f.endswith(".tar.gz"):
            referenced |= _read_manifest(os.path.join(out_dir, f)) or set()
    for f in os.listdir(store):
        if f not in referenced and not f.endswith(".partial"):
            os.remove(os.path.join(store, f))


def _s3_keys(client, prefix):
    c = current_app.config
    keys, token = [], None
    while True:
        kw = {"Bucket": c["BACKUP_S3_BUCKET"], "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = client.list_objects_v2(**kw)
        keys += [o["Key"] for o in resp.get("Contents", [])]
        if not resp.get("IsTruncated"):
            return keys
        token = resp.get("NextContinuationToken")


def _s3_sync(client, archive, files, out_dir):
    c = current_app.config
    bucket, prefix = c["BACKUP_S3_BUCKET"], c["BACKUP_S3_PREFIX"]
    have = {k[len(prefix + "uploads/"):] for k in _s3_keys(client, prefix + "uploads/")}
    for f in files:
        if f not in have:
            client.upload_file(os.path.join(out_dir, "uploads", f), bucket, f"{prefix}uploads/{f}")
    key = prefix + os.path.basename(archive)
    client.upload_file(archive, bucket, key)
    archives = sorted(k for k in _s3_keys(client, prefix + PREFIX) if k.endswith(".tar.gz"))
    keep = c["BACKUP_KEEP"]
    for k in archives[:-keep] if keep > 0 else []:
        client.delete_object(Bucket=bucket, Key=k)
    # Uploads referenced by the kept local manifests are what the kept remote archives need.
    referenced = set()
    for f in os.listdir(out_dir):
        if f.startswith(PREFIX) and f.endswith(".tar.gz"):
            referenced |= _read_manifest(os.path.join(out_dir, f)) or set()
    for f in have - referenced - set(files):
        client.delete_object(Bucket=bucket, Key=f"{prefix}uploads/{f}")
    return f"s3://{bucket}/{key}"


def run_backup(run):
    """Execute a BackupRun row (already committed as queued)."""
    c = current_app.config
    run.status = "running"
    run.destination = destination()
    db.session.commit()
    try:
        files = _upload_files()
        copied = sync_uploads(c["BACKUP_DIR"], files)
        archive = create_archive(c["BACKUP_DIR"], files)
        run.size = os.path.getsize(archive) + copied
        run.location = archive
        _prune_local(c["BACKUP_DIR"], c["BACKUP_KEEP"])
        if s3_enabled():
            run.location = _s3_sync(_s3(), archive, files, c["BACKUP_DIR"])
        run.status = "success"
        run.error = None
    except Exception as e:  # noqa: BLE001
        log.exception("Backup failed")
        run.status = "failed"
        run.error = str(e)[:2000]
    run.finished_at = utcnow()
    db.session.commit()
    return run


def maybe_run_backups(now=None):
    """Called by the worker: run queued manual backups and the nightly scheduled one."""
    c = current_app.config
    now = now or utcnow()
    queued = BackupRun.query.filter_by(status="queued").order_by(BackupRun.created_at).all()
    for run in queued:
        run_backup(run)
    if not c["BACKUP_ENABLED"] or now.hour != c["BACKUP_HOUR_UTC"]:
        return len(queued)
    since = now - timedelta(hours=20)
    recent = BackupRun.query.filter(BackupRun.trigger == "schedule", BackupRun.created_at > since).first()
    if recent is None:
        run = BackupRun(status="queued", trigger="schedule", created_at=now)
        db.session.add(run)
        db.session.commit()
        run_backup(run)
        return len(queued) + 1
    return len(queued)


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
    disk = 0
    archives = 0
    if os.path.isdir(out_dir):
        for root, _dirs, fs in os.walk(out_dir):
            for f in fs:
                disk += os.path.getsize(os.path.join(root, f))
                archives += root == out_dir and f.startswith(PREFIX)
    return jsonify({
        "disk_used": disk,
        "archives": archives,
        "enabled": c["BACKUP_ENABLED"],
        "destination": destination(),
        "off_server": s3_enabled(),
        "schedule": _schedule_text(),
        "hour_utc": c["BACKUP_HOUR_UTC"],
        "keep": c["BACKUP_KEEP"],
        "last": last.to_dict() if last else None,
        "last_success_at": iso(last_success.finished_at) if last_success else None,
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
