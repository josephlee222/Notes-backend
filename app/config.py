import os
from datetime import timedelta


def _bool(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# Only for development: anyone can read it here, and with it sign in as anyone. `flask check-config` stops a server that
# would start with it.
DEV_SECRET = "dev-secret-change-me-please-0123456789"


class Config:
    DATA_DIR = os.environ.get("DATA_DIR", os.path.abspath("data"))
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", "sqlite:///" + os.path.join(DATA_DIR, "notes.db")
    )
    # As many connections as there are threads asking at once (5 are kept open). The default stops at 15, and the 16th
    # thread would wait up to 30 seconds for one.
    SQLALCHEMY_ENGINE_OPTIONS = {"max_overflow": -1}
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", os.path.join(DATA_DIR, "uploads"))
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_UPLOAD_MB", "25")) * 1024 * 1024

    # Each one stands in for the other when only one is set.
    SECRET_KEY = os.environ.get("SECRET_KEY") or os.environ.get("JWT_SECRET_KEY") or DEV_SECRET
    JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY") or SECRET_KEY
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
    # A sync also looks this many seconds further back than it was asked to: a note being saved during the last one
    # has a time from before it, but wasn't there to be seen yet.
    SYNC_OVERLAP = float(os.environ.get("SYNC_OVERLAP", "10"))
    # Ask search engines to leave public notebooks out of their results.
    PUBLIC_NOINDEX = _bool("PUBLIC_NOINDEX", False)
    TRASH_RETENTION_DAYS = int(os.environ.get("TRASH_RETENTION_DAYS", "30"))
    # Uploads that nothing has used for this many days are deleted (app/file_uses.py); 0 keeps them for ever. At least 7:
    # for that long a device may still put an upload in the note it was made for (src/uploads/queue.js in the web app).
    UNUSED_FILES_DAYS = int(os.environ.get("UNUSED_FILES_DAYS", "30"))
    if UNUSED_FILES_DAYS > 0:
        UNUSED_FILES_DAYS = max(UNUSED_FILES_DAYS, 7)
    VERSION_INTERVAL_SECONDS = int(os.environ.get("VERSION_INTERVAL_SECONDS", "300"))
    MAX_VERSIONS_PER_NOTE = int(os.environ.get("MAX_VERSIONS_PER_NOTE", "50"))
    VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
    VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
    VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://notes.cat2.link")
    # Tests set this to register push services on this machine; never in production.
    PUSH_ALLOW_PRIVATE = _bool("PUSH_ALLOW_PRIVATE", False)
    REMINDER_POLL_SECONDS = int(os.environ.get("REMINDER_POLL_SECONDS", "30"))

    # Make image thumbnails after the upload request has answered (off in tests: made in the request).
    THUMBS_IN_BACKGROUND = _bool("THUMBS_IN_BACKGROUND", True)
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

    # Gzip JSON answers larger than GZIP_MIN_BYTES (level 1-9; 0 turns it off). See app/compress.py.
    GZIP_LEVEL = int(os.environ.get("GZIP_LEVEL", "1"))
    GZIP_MIN_BYTES = int(os.environ.get("GZIP_MIN_BYTES", "2048"))

    # Live editing over WebSocket (live_server/, its own uvicorn process on LIVE_PORT). Off: editors poll.
    LIVE_WS_ENABLED = _bool("LIVE_WS_ENABLED", True)
    LIVE_PORT = int(os.environ.get("LIVE_PORT", "8002"))
    # How often the WebSocket server looks for updates made through polling or other processes (seconds).
    LIVE_TICK_SECONDS = float(os.environ.get("LIVE_TICK_SECONDS", "0.2"))
    # Where live-server processes register for instant wake-ups (app/live_wake.py); default: under
    # WORKER_HEARTBEAT_DIR. LIVE_WORKERS (entrypoint.sh) sets how many processes serve WebSockets.
    LIVE_WAKE_DIR = os.environ.get("LIVE_WAKE_DIR", "")

    # User-agent prefixes of retired apps: they can sign in and read but not write (410). Empty = none.
    RETIRED_CLIENT_AGENTS = os.environ.get("RETIRED_CLIENT_AGENTS", "okhttp/")
    TRUST_CF_CONNECTING_IP = _bool("TRUST_CF_CONNECTING_IP", True)
    RATE_LIMIT_WINDOW_MINUTES = int(os.environ.get("RATE_LIMIT_WINDOW_MINUTES", "15"))
    LOGIN_MAX_PER_USERNAME = int(os.environ.get("LOGIN_MAX_PER_USERNAME", "8"))
    # Across all addresses; only addresses that also failed for that username are then blocked.
    LOGIN_MAX_PER_USERNAME_ALL = int(os.environ.get("LOGIN_MAX_PER_USERNAME_ALL", "40"))
    LOGIN_MAX_PER_IP = int(os.environ.get("LOGIN_MAX_PER_IP", "30"))
    # While that goes on, addresses that never signed in to the account share one try per this many seconds.
    LOGIN_TURN_SECONDS = float(os.environ.get("LOGIN_TURN_SECONDS", "10"))
    REGISTER_MAX_PER_IP = int(os.environ.get("REGISTER_MAX_PER_IP", "10"))
    PASSWORD_MIN_LENGTH = int(os.environ.get("PASSWORD_MIN_LENGTH", "8"))  # new passwords; older ones keep working
    WORKER_HEARTBEAT_DIR = os.environ.get("WORKER_HEARTBEAT_DIR", "/tmp")
    WORKER_STALE_SECONDS = int(os.environ.get("WORKER_STALE_SECONDS", "300"))
    WORKER_CHECK_ENABLED = _bool("WORKER_CHECK_ENABLED", False)

    PUBLIC_MAX_PER_MINUTE = int(os.environ.get("PUBLIC_MAX_PER_MINUTE", "120"))
    OG_MAX_PER_MINUTE = int(os.environ.get("OG_MAX_PER_MINUTE", "600"))

    # ---- MCP server and its OAuth authorization server ----
    # Global switch; admins can also turn MCP off at runtime from the Admin hub.
    MCP_ENABLED = _bool("MCP_ENABLED", True)
    # The MCP endpoint's exact URL: the OAuth "resource" that tokens are bound to.
    MCP_RESOURCE_URL = os.environ.get("MCP_RESOURCE_URL", "https://notes-mcp.cat2.link/mcp").rstrip("/")
    # OAuth issuer: this API's public origin.
    OAUTH_ISSUER = os.environ.get("OAUTH_ISSUER", "https://notes-api.cat2.link").rstrip("/")
    MCP_PORT = int(os.environ.get("MCP_PORT", "8001"))
    MCP_ACCESS_TOKEN_SECONDS = int(os.environ.get("MCP_ACCESS_TOKEN_SECONDS", "3600"))
    MCP_REFRESH_TOKEN_DAYS = int(os.environ.get("MCP_REFRESH_TOKEN_DAYS", "60"))
    # A rotated refresh token presented again within this many seconds (a retry) gets new tokens instead of
    # disconnecting the app.
    MCP_REFRESH_GRACE_SECONDS = int(os.environ.get("MCP_REFRESH_GRACE_SECONDS", "30"))
    MCP_ACCESS_LOG = _bool("MCP_ACCESS_LOG", True)
    # MCP requests running longer than this are cut off with a 504; ones over MCP_SLOW_REQUEST_MS log a warning.
    MCP_REQUEST_TIMEOUT_SECONDS = int(os.environ.get("MCP_REQUEST_TIMEOUT_SECONDS", "120"))
    MCP_SLOW_REQUEST_MS = int(os.environ.get("MCP_SLOW_REQUEST_MS", "2000"))
    MCP_IDLE_REVOKE_DAYS = int(os.environ.get("MCP_IDLE_REVOKE_DAYS", "90"))
    MCP_AUDIT_RETENTION_DAYS = int(os.environ.get("MCP_AUDIT_RETENTION_DAYS", "90"))
    MCP_CALLS_PER_MINUTE = int(os.environ.get("MCP_CALLS_PER_MINUTE", "120"))
    MCP_WRITES_PER_MINUTE = int(os.environ.get("MCP_WRITES_PER_MINUTE", "30"))
    MCP_WRITES_PER_DAY = int(os.environ.get("MCP_WRITES_PER_DAY", "1000"))
    MCP_TRASH_PER_HOUR = int(os.environ.get("MCP_TRASH_PER_HOUR", "50"))
    MCP_UPLOADS_PER_HOUR = int(os.environ.get("MCP_UPLOADS_PER_HOUR", "20"))
    # Interactive cards in AI apps (MCP Apps). Off here means text only, whatever the admin hub says.
    MCP_APPS_ENABLED = _bool("MCP_APPS_ENABLED", True)
    # The one origin cards may load images from (default: PUBLIC_URL, else OAUTH_ISSUER).
    MCP_UI_IMAGE_ORIGIN = os.environ.get("MCP_UI_IMAGE_ORIGIN", "").rstrip("/") or None
    OAUTH_MAX_PER_MINUTE = int(os.environ.get("OAUTH_MAX_PER_MINUTE", "20"))
    # Apps one address may register in a day (POST /oauth/register needs no account).
    OAUTH_REGISTER_MAX_PER_DAY = int(os.environ.get("OAUTH_REGISTER_MAX_PER_DAY", "50"))
    # Tests set this to allow http:// CIMD URLs on localhost; never in production.
    OAUTH_CIMD_ALLOW_PRIVATE = _bool("OAUTH_CIMD_ALLOW_PRIVATE", False)

    # Custom modules (app/modules/custom): packages live under MODULES_DIR and are served on their own origin,
    # MODULES_EXT_ORIGIN (one more domain of this app, e.g. https://notes-ext.cat2.link). Unset: packages can be
    # installed but aren't served, so the apps can't open them.
    MODULES_DIR = os.environ.get("MODULES_DIR", os.path.join(DATA_DIR, "modules"))
    MODULES_EXT_ORIGIN = os.environ.get("MODULES_EXT_ORIGIN", "").rstrip("/") or None
    MODULE_MAX_ZIP_MB = float(os.environ.get("MODULE_MAX_ZIP_MB", "10"))
    MODULE_MAX_UNZIPPED_MB = float(os.environ.get("MODULE_MAX_UNZIPPED_MB", "25"))
    MODULE_MAX_FILES = int(os.environ.get("MODULE_MAX_FILES", "500"))
    # Calls custom modules make for the signed-in person (app/modules/custom/rpc.py), per person and module. Calls are
    # counted in each web process (WEB_WORKERS), so that many times as many get through; changes are counted together.
    MODULE_CALLS_PER_MINUTE = int(os.environ.get("MODULE_CALLS_PER_MINUTE", "240"))
    MODULE_WRITES_PER_MINUTE = int(os.environ.get("MODULE_WRITES_PER_MINUTE", "30"))
    MODULE_WRITES_PER_DAY = int(os.environ.get("MODULE_WRITES_PER_DAY", "1000"))
    # Modules that people asked an admin to install (app/modules/custom/asked.py): how many of one person may wait, and how
    # large the zips that wait may be together, those of one person and all.
    MODULE_ASKS_PER_PERSON = int(os.environ.get("MODULE_ASKS_PER_PERSON", "5"))
    MODULE_ASKED_MB_PER_PERSON = float(os.environ.get("MODULE_ASKED_MB_PER_PERSON", "15"))
    MODULE_ASKED_MB = float(os.environ.get("MODULE_ASKED_MB", "50"))
    # What a module may keep on the server for each person (app/modules/custom/storage.py).
    MODULE_STORAGE_KB = int(os.environ.get("MODULE_STORAGE_KB", "1024"))
    # What people may share in one module's gallery, all together (app/modules/custom/gallery.py).
    MODULE_GALLERY_MB = float(os.environ.get("MODULE_GALLERY_MB", "100"))
    # Webhooks (app/modules/custom/webhooks.py): a note's change is sent this long after the last edit, but at most
    # MODULE_WEBHOOK_MAX_WAIT seconds after the first one.
    MODULE_WEBHOOK_DELAY = float(os.environ.get("MODULE_WEBHOOK_DELAY", "10"))
    MODULE_WEBHOOK_MAX_WAIT = float(os.environ.get("MODULE_WEBHOOK_MAX_WAIT", "60"))
    # Tests set this to allow http:// and local addresses; never in production.
    MODULE_WEBHOOK_ALLOW_PRIVATE = _bool("MODULE_WEBHOOK_ALLOW_PRIVATE", False)

    ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
