"""Nightly backups of the SQLite database and uploads folder.

Each backup is a .tar.gz holding a consistent SQLite snapshot (via the sqlite3 backup API) and
the uploads folder. It is written to BACKUP_DIR and, when BACKUP_S3_* is configured, uploaded to
an S3-compatible bucket. The newest BACKUP_KEEP archives are kept in each place.
"""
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


def create_archive(out_dir):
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
            uploads = current_app.config["UPLOAD_FOLDER"]
            if os.path.isdir(uploads):
                tar.add(uploads, arcname="uploads")
        os.replace(partial, archive)
    return archive


def _prune_local(out_dir, keep):
    files = sorted(f for f in os.listdir(out_dir) if f.startswith(PREFIX) and f.endswith(".tar.gz"))
    for f in files[:-keep] if keep > 0 else []:
        os.remove(os.path.join(out_dir, f))


def _prune_s3(client, keep):
    c = current_app.config
    resp = client.list_objects_v2(Bucket=c["BACKUP_S3_BUCKET"], Prefix=c["BACKUP_S3_PREFIX"] + PREFIX)
    keys = sorted(o["Key"] for o in resp.get("Contents", []))
    for k in keys[:-keep] if keep > 0 else []:
        client.delete_object(Bucket=c["BACKUP_S3_BUCKET"], Key=k)


def run_backup(run):
    """Execute a BackupRun row (already committed as queued)."""
    c = current_app.config
    run.status = "running"
    run.destination = destination()
    db.session.commit()
    try:
        archive = create_archive(c["BACKUP_DIR"])
        run.size = os.path.getsize(archive)
        run.location = archive
        if s3_enabled():
            client = _s3()
            key = c["BACKUP_S3_PREFIX"] + os.path.basename(archive)
            client.upload_file(archive, c["BACKUP_S3_BUCKET"], key)
            run.location = f"s3://{c['BACKUP_S3_BUCKET']}/{key}"
            _prune_s3(client, c["BACKUP_KEEP"])
        _prune_local(c["BACKUP_DIR"], c["BACKUP_KEEP"])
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
    return jsonify({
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
