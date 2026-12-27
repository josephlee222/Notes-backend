"""Background workers.

- "main": reminders (every REMINDER_POLL_SECONDS), hourly trash purge and other tidying up. A thread of its own
  sends custom modules' webhooks, so slow receivers never delay reminders.
- "slow": OCR of new images, backups and the clean-up of unused files, so long jobs never delay reminders.
- "mcp": not a worker loop; the MCP server process (mcp_server/) writes this heartbeat while it runs.
- "live": likewise, written by the live-editing WebSocket server (live_server/).

Each worker writes a heartbeat file; /api/health reports a stale or missing one. The entrypoint
restarts a worker process if it exits.
"""
import logging
import os
import threading
import time

from flask import current_app

from .extensions import db
from .models import utcnow

log = logging.getLogger(__name__)
KINDS = ("main", "slow", "mcp", "live")
STARTED_AT = time.time()


def heartbeat_path(kind):
    return os.path.join(current_app.config["WORKER_HEARTBEAT_DIR"], f"notes-worker-{kind}.hb")


def beat(kind):
    path = heartbeat_path(kind)
    tmp = f"{path}.{os.getpid()}"  # (there are several live servers)
    with open(tmp, "w") as f:
        f.write(str(time.time()))
    os.replace(tmp, path)


def worker_status():
    """{kind: {"ok": bool, "age": seconds|None}} for every worker."""
    stale = current_app.config["WORKER_STALE_SECONDS"]
    out = {}
    for kind in KINDS:
        if kind == "mcp" and not current_app.config.get("MCP_ENABLED", True):
            continue  # the MCP server process is not started when MCP is off
        if kind == "live" and not current_app.config.get("LIVE_WS_ENABLED", True):
            continue
        try:
            age = time.time() - os.path.getmtime(heartbeat_path(kind))
        except OSError:
            age = None
        # Allow a grace period right after the container starts.
        ok = (age is not None and age < stale) or (age is None and time.time() - STARTED_AT < stale)
        out[kind] = {"ok": ok, "age": None if age is None else round(age)}
    return out


def _main_iteration(state):
    from .notes import purge_expired_trash, tidy_after_update
    from .push import send_due_reminders
    from .utils import prune_attempts

    # Beats between devices too: a few slow push services in a row must not make the worker look stuck.
    n = send_due_reminders(beat=lambda: beat("main"))
    if n:
        log.info("Sent %d reminder(s)", n)
    if time.time() - state["last_hourly"] > 3600:
        purge_expired_trash()
        tidy_after_update()
        prune_attempts(utcnow())
        from .mcp_auth import prune as prune_mcp
        prune_mcp(utcnow())
        from .live import prune as prune_live
        prune_live(utcnow())
        from .modules.custom.rpc import prune as prune_modules
        prune_modules(utcnow())
        db.session.commit()
        optimize_database()
        state["last_hourly"] = time.time()


def optimize_database():
    """Refresh SQLite's query planner statistics (cheap; only re-analyses tables that changed) and fold the
    write-ahead log back into the database file."""
    if not db.engine.url.drivername.startswith("sqlite"):
        return
    with db.engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA optimize")
        conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")


def _slow_iteration(state):
    from .backups import maybe_run_backups
    from .ocr import process_pending_ocr

    from .thumbs import backfill, backfill_sizes

    maybe_run_backups()  # first, so trouble with a picture never keeps backups from running
    _clean_up_files(state)
    if current_app.config["OCR_ENABLED"]:
        process_pending_ocr(limit=3)
    backfill_sizes(limit=200)
    backfill(limit=20)


def _clean_up_files(state):
    """Files nobody uses any more, once a night after the backup. When that fails nothing has been deleted; the rest of
    this worker's jobs go on, and it is tried again in an hour."""
    from .file_uses import clean_up

    if time.time() < state.get("files_after", 0):
        return
    try:
        clean_up()
    except Exception:  # noqa: BLE001
        log.exception("Looking for unused files failed")
        db.session.rollback()
        state["files_after"] = time.time() + 3600


def run_worker(kind):
    if kind not in ("main", "slow"):
        raise ValueError(f"unknown worker kind {kind!r}")
    interval = current_app.config["REMINDER_POLL_SECONDS"] if kind == "main" else 30
    step = _main_iteration if kind == "main" else _slow_iteration
    state = {"last_hourly": 0}
    app = current_app._get_current_object()

    if kind == "slow":
        # Backups and OCR can legitimately run for minutes: beat from a side thread while the
        # process is alive, so only a crash or a dead process makes the heartbeat stale.
        def ticker():
            while True:
                with app.app_context():
                    beat(kind)
                time.sleep(30)
        threading.Thread(target=ticker, daemon=True).start()
    else:
        from .modules.custom import webhooks
        threading.Thread(target=webhooks.run, args=(app,), name="webhooks", daemon=True).start()

    log.info("%s worker started (every %ss)", kind, interval)
    while True:
        try:
            step(state)
        except Exception:  # noqa: BLE001
            log.exception("%s worker iteration failed", kind)
            db.session.rollback()
        finally:
            db.session.remove()
        if kind == "main":
            beat(kind)
        time.sleep(interval)
