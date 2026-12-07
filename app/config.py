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

    ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
