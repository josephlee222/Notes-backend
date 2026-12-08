import os
from datetime import timedelta


def _bool(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


class Config:
    DATA_DIR = os.environ.get("DATA_DIR", os.path.abspath("data"))
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", "sqlite:///" + os.path.join(DATA_DIR, "notes.db")
    )
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", os.path.join(DATA_DIR, "uploads"))
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_UPLOAD_MB", "10")) * 1024 * 1024

    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me-please-0123456789")
    JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY", SECRET_KEY)
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(days=int(os.environ.get("JWT_EXPIRES_DAYS", "30")))

    CORS_ORIGINS = [
        o.strip()
        for o in os.environ.get(
            "CORS_ORIGINS", "https://notes.cat2.link,http://localhost:5173"
        ).split(",")
        if o.strip()
    ]
    ALLOW_REGISTRATION = _bool("ALLOW_REGISTRATION", True)
    # Public base URL used to build absolute image URLs (optional).
    PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")

    FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://notes.cat2.link").rstrip("/")
    # Default image quota for new users in MB; empty or 0 means unlimited.
    DEFAULT_STORAGE_QUOTA_MB = float(os.environ.get("DEFAULT_STORAGE_QUOTA_MB", "100") or 0)
    TRASH_RETENTION_DAYS = int(os.environ.get("TRASH_RETENTION_DAYS", "30"))
    VERSION_INTERVAL_SECONDS = int(os.environ.get("VERSION_INTERVAL_SECONDS", "300"))
    MAX_VERSIONS_PER_NOTE = int(os.environ.get("MAX_VERSIONS_PER_NOTE", "50"))
    VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
    VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
    VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://notes.cat2.link")
    REMINDER_POLL_SECONDS = int(os.environ.get("REMINDER_POLL_SECONDS", "30"))

    OCR_ENABLED = _bool("OCR_ENABLED", True)
    OCR_LANG = os.environ.get("OCR_LANG", "eng")
    BACKUP_ENABLED = _bool("BACKUP_ENABLED", True)
    BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(DATA_DIR, "backups"))
    BACKUP_HOUR_UTC = int(os.environ.get("BACKUP_HOUR_UTC", "18"))
    BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "14"))
    BACKUP_S3_BUCKET = os.environ.get("BACKUP_S3_BUCKET", "")
    BACKUP_S3_ENDPOINT = os.environ.get("BACKUP_S3_ENDPOINT", "")
    BACKUP_S3_REGION = os.environ.get("BACKUP_S3_REGION", "auto")
    BACKUP_S3_ACCESS_KEY = os.environ.get("BACKUP_S3_ACCESS_KEY", "")
    BACKUP_S3_SECRET_KEY = os.environ.get("BACKUP_S3_SECRET_KEY", "")
    BACKUP_S3_PREFIX = os.environ.get("BACKUP_S3_PREFIX", "notes-api/")

    TRUST_CF_CONNECTING_IP = _bool("TRUST_CF_CONNECTING_IP", True)
    RATE_LIMIT_WINDOW_MINUTES = int(os.environ.get("RATE_LIMIT_WINDOW_MINUTES", "15"))
    LOGIN_MAX_PER_USERNAME = int(os.environ.get("LOGIN_MAX_PER_USERNAME", "8"))
    LOGIN_MAX_PER_IP = int(os.environ.get("LOGIN_MAX_PER_IP", "30"))
    REGISTER_MAX_PER_IP = int(os.environ.get("REGISTER_MAX_PER_IP", "10"))
    WORKER_HEARTBEAT_DIR = os.environ.get("WORKER_HEARTBEAT_DIR", "/tmp")
    WORKER_STALE_SECONDS = int(os.environ.get("WORKER_STALE_SECONDS", "300"))
    WORKER_CHECK_ENABLED = _bool("WORKER_CHECK_ENABLED", False)

    PUBLIC_MAX_PER_MINUTE = int(os.environ.get("PUBLIC_MAX_PER_MINUTE", "120"))
    OG_MAX_PER_MINUTE = int(os.environ.get("OG_MAX_PER_MINUTE", "600"))

    ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
