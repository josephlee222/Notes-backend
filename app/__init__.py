import os
import sqlite3
import time
from datetime import date, datetime

from flask import Flask, g, jsonify, request
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import PyJWTError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import Config
from .extensions import cors, db, jwt, migrate
from .http_body import JsonRequest
from .models import iso, utcnow
from .utils import APIError

# Python 3.12 deprecated sqlite3's built-in date/datetime adapters. Register the same text format explicitly
# ("YYYY-MM-DD HH:MM:SS[.ffffff]"), which raw SQL in migrations relies on; ORM columns format their own values.
sqlite3.register_adapter(datetime, lambda d: d.isoformat(" "))
sqlite3.register_adapter(date, lambda d: d.isoformat())

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "migrations")


@migrate.configure
def _module_migrations(config):
    """Alembic finds the core revisions in migrations/versions and each module's branch in its own folder."""
    from .modules import migration_dirs

    config.set_main_option("path_separator", "os")
    config.set_main_option("version_locations", os.pathsep.join([os.path.join(MIGRATIONS_DIR, "versions"), *migration_dirs()]))
    return config


def create_app(config_overrides=None):
    app = Flask(__name__)
    from .json_provider import FastJSONProvider
    app.json = FastJSONProvider(app)
    app.request_class = JsonRequest
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if uri.startswith("sqlite:///") and not uri.startswith("sqlite:///:memory:"):
        os.makedirs(os.path.dirname(uri[len("sqlite:///"):]) or ".", exist_ok=True)

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    from .mcp_proxy import wrap as wrap_mcp_host

    wrap_mcp_host(app)
    from .modules.custom.ext_host import wrap as wrap_module_host

    wrap_module_host(app)

    db.init_app(app)
    migrate.init_app(app, db, directory=MIGRATIONS_DIR, render_as_batch=True)
    jwt.init_app(app)
    cors.init_app(
        app,
        resources={r"/api/public/*": {"origins": "*"}, r"/api/*": {"origins": app.config["CORS_ORIGINS"]},
                   r"/uploads/*": {"origins": "*"},
                   # OAuth for AI apps: browser-based MCP clients call these from their own origin.
                   r"/oauth/*": {"origins": "*"}, r"/.well-known/*": {"origins": "*"}},
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["Retry-After", "Server-Timing"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        max_age=86400,
    )

    from . import (admin, appearance, auth, backups, label_prefs, label_uses, marketplace, mcp_api, notes, oauth, push,
                   reminder_actions, social, transfer, uploads)
    from .cli import register_cli

    app.register_blueprint(auth.bp)
    app.register_blueprint(notes.bp)
    app.register_blueprint(uploads.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(push.bp)
    app.register_blueprint(reminder_actions.bp)
    app.register_blueprint(transfer.bp)
    app.register_blueprint(marketplace.bp)
    app.register_blueprint(backups.bp)
    app.register_blueprint(social.bp)
    app.register_blueprint(label_prefs.bp)
    app.register_blueprint(appearance.bp)
    app.register_blueprint(label_uses.bp)
    app.register_blueprint(oauth.bp)
    app.register_blueprint(mcp_api.bp)
    from . import live
    app.register_blueprint(live.bp)
    from . import csp
    app.register_blueprint(csp.bp)
    from . import modules
    app.register_blueprint(modules.bp)
    from .modules.custom import asked as module_asks
    from .modules.custom import gallery as module_gallery
    from .modules.custom import rpc as module_rpc
    from .modules.custom import tries as module_tries

    app.register_blueprint(module_rpc.bp)
    app.register_blueprint(module_asks.bp)
    app.register_blueprint(module_gallery.bp)
    app.register_blueprint(module_tries.bp)
    app.register_error_handler(modules.ModuleOff, modules.module_off_response)
    register_cli(app)
    from . import compress
    compress.init_app(app)

    # Account data must never be cached by a browser or proxy: responses differ per signed-in user but
    # share the same URL. Public pages set their own Cache-Control and keep it.
    # Server-Timing: how long the API itself took, so a browser's network panel (and the app) can tell
    # server time apart from time spent on the network between the device and this server.
    @app.before_request
    def _start_timer():
        g._t0 = time.perf_counter()

    # Retired apps (the old Android app, which sends okhttp's default user agent) may still sign in and
    # read, but can't write: they replace notes whole instead of merging, so their saves would undo
    # newer edits made on the web.
    retired = tuple(a.strip().lower() for a in app.config["RETIRED_CLIENT_AGENTS"].split(",") if a.strip())

    @app.before_request
    def _refuse_retired_clients():
        if (retired and request.method not in ("GET", "HEAD", "OPTIONS") and request.path.startswith("/api/")
                and request.path != "/api/auth/login"
                and (request.headers.get("User-Agent") or "").lower().startswith(retired)):
            return jsonify({"error": "This app has been retired. Please use Notes on the web at "
                                     f"{app.config['FRONTEND_URL']} (you can install it from your browser)."}), 410

    @app.after_request
    def _server_timing(resp):
        t0 = g.get("_t0")
        if t0 is not None and request.path.startswith("/api/"):
            resp.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - t0) * 1000:.1f}"
        return resp

    @app.after_request
    def no_store_api(resp):
        if request.path.startswith("/api/") and "Cache-Control" not in resp.headers:
            resp.headers["Cache-Control"] = "no-store"
            resp.vary.add("Authorization")
        return resp

    @app.get("/api/health")
    def health():
        from .worker import worker_status

        db.session.execute(db.text("SELECT 1"))
        body = {"status": "ok", "time": iso(utcnow())}
        if app.config["WORKER_CHECK_ENABLED"]:
            workers = worker_status()
            body["workers"] = workers
            if not all(w["ok"] for w in workers.values()):
                body["status"] = "degraded"
                return jsonify(body), 503
        return jsonify(body)

    @app.get("/api/config")
    def public_config():
        return jsonify({
            "allow_registration": app.config["ALLOW_REGISTRATION"],
            "push_enabled": push.push_enabled(),
            "vapid_public_key": app.config.get("VAPID_PUBLIC_KEY") or None,
            "trash_retention_days": app.config["TRASH_RETENTION_DAYS"],
        })

    @app.get("/")
    def index():
        return jsonify({"name": "notes-api", "docs": "See README.md", "health": "/api/health"})

    @app.errorhandler(APIError)
    def handle_api_error(e):
        # code / extra: a machine-readable reason and details for the apps (e.g. custom module calls).
        resp = jsonify({"error": e.message, **({"code": e.code} if getattr(e, "code", None) else {}),
                        **(getattr(e, "extra", None) or {})})
        resp.status_code = e.status
        if getattr(e, "retry_after", None):
            resp.headers["Retry-After"] = str(e.retry_after)
        return resp

    @app.errorhandler(HTTPException)
    def handle_http(e):
        return jsonify({"error": e.description or e.name}), e.code

    @app.errorhandler(OverflowError)
    def handle_overflow(e):
        # An id, page or time past what the database can hold: nothing can be there.
        return jsonify({"error": "That number or date is out of range"}), 400

    def _auth_error(msg):
        return jsonify({"error": msg}), 401

    jwt.unauthorized_loader(lambda reason: _auth_error("Missing or invalid Authorization header"))
    jwt.invalid_token_loader(lambda reason: _auth_error("Invalid token"))
    jwt.expired_token_loader(lambda header, payload: _auth_error("Token expired"))

    @app.errorhandler(JWTExtendedException)
    @app.errorhandler(PyJWTError)
    def handle_jwt(e):
        return _auth_error("Invalid token")

    return app
