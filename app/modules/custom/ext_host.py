"""Serves custom modules' files on their own origin (MODULES_EXT_ORIGIN, e.g. notes-ext.cat2.link).

Coolify routes every domain of the app to gunicorn, so requests for that host arrive here like the API's (the same
way as mcp_proxy.py). Paths are /<module id>/<version>/<file>; only installed versions exist on disk. A separate
origin keeps a module away from the app's storage and its sign-in token; the headers keep each module to its own
files, pictures uploaded to Notes and the hosts its module.json declares, and let only the app frame it.

That holds back mistakes and nosy libraries, not a module that means harm: one that may read notes can still pass them
on (browsers don't let a page switch WebRTC off yet, and a picture's address can be written into a note). So the apps
tell people to use only modules they trust; don't promise more anywhere.
"""
import json
import os
import re
from urllib.parse import urlparse

from werkzeug.security import safe_join
from werkzeug.wrappers import Response
from werkzeug.wsgi import wrap_file

from . import FILE_TYPES, ID_RE, VERSION_RE

PATH_RE = re.compile(r"^/([a-z][a-z0-9-]{2,31})/([^/]{1,40})/(.*)$")
COMMON = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), display-capture=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    # Module pages run in frames without an origin (sandbox without allow-same-origin), so their own module
    # scripts, fonts and fetches are cross-origin requests from "null". The files are public anyway.
    "Access-Control-Allow-Origin": "*",
}


def module_csp(origin, module_id, version, network, uploads, frame_ancestors):
    """The policy for one module's pages: its own files only (by path), plus the hosts it declared and, for pictures,
    the ones uploaded to Notes (`uploads`, the address they are under)."""
    own = f"{origin}/{module_id}/{version}/"
    hosts = "".join(f" {host}" for host in network)
    return "; ".join([
        "default-src 'none'",
        f"script-src {own}",
        f"style-src {own} 'unsafe-inline'",
        f"img-src {own} data: blob: {uploads}{hosts}",
        f"font-src {own} data:",
        f"media-src {own} blob:",
        f"connect-src {own}{hosts}",
        f"worker-src {own}",
        "frame-src 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "webrtc 'block'",  # in the standard; browsers that don't know it yet pass it over
        f"frame-ancestors {' '.join(frame_ancestors) or chr(39) + 'none' + chr(39)}",
    ])


class ExtHost:
    def __init__(self, app, host, origin, modules_dir, uploads, frame_ancestors):
        self.app = app
        self.host = host
        self.origin = origin
        self.modules_dir = modules_dir
        self.uploads = uploads
        self.frame_ancestors = frame_ancestors
        self._manifests = {}

    def __call__(self, environ, start_response):
        host = (environ.get("HTTP_HOST") or "").split(":")[0].lower()
        if host != self.host:
            return self.app(environ, start_response)
        return self.serve(environ)(environ, start_response)

    def _manifest(self, folder):
        path = os.path.join(folder, "module.json")
        mtime = os.path.getmtime(path)
        hit = self._manifests.get(folder)
        if hit and hit[0] == mtime:
            return hit[1]
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        self._manifests[folder] = (mtime, m)
        return m

    def _plain(self, status, text):
        return Response(text + "\n", status=status, headers={**COMMON, "Content-Type": "text/plain; charset=utf-8",
                                                               "Cache-Control": "no-store"})

    def serve(self, environ):
        if environ.get("REQUEST_METHOD") not in ("GET", "HEAD"):
            return self._plain(405, "Method not allowed")
        m = PATH_RE.match(environ.get("PATH_INFO") or "")
        if not m:
            return self._plain(404, "Notes modules")
        module_id, version, rel = m.groups()
        if not ID_RE.match(module_id) or not VERSION_RE.match(version):
            return self._plain(404, "Not found")
        folder = safe_join(self.modules_dir, module_id, version)
        if not folder or not os.path.isfile(os.path.join(folder, "module.json")):
            return self._plain(404, "Not found")
        manifest = self._manifest(folder)
        rel = rel or manifest.get("entry", "index.html")
        ext = os.path.splitext(rel)[1].lower()
        path = safe_join(folder, *rel.split("/"))
        if rel == "module.json" or ext not in FILE_TYPES or not path or not os.path.isfile(path):
            return self._plain(404, "Not found")
        headers = {**COMMON, "Content-Type": FILE_TYPES[ext],
                   # A version's files never change (an update is a new version path).
                   "Cache-Control": "public, max-age=31536000, immutable",
                   "Content-Security-Policy": module_csp(self.origin, module_id, version, manifest.get("network", []),
                                                         self.uploads, self.frame_ancestors)}
        if ext in (".html",):
            # Kept for a few minutes in the browser only, so a note with many of a module's code blocks asks once
            # (a removed module is gone from the app at once either way). no-transform keeps Cloudflare
            # from rewriting them (Rocket Loader, the analytics beacon): the page's CSP would block what it adds,
            # and Rocket Loader stops the module's own scripts from running.
            headers["Cache-Control"] = "private, max-age=300, no-transform"
        f = open(path, "rb")
        headers["Content-Length"] = str(os.fstat(f.fileno()).st_size)
        resp = Response(wrap_file(environ, f), headers=headers, direct_passthrough=True)
        if environ.get("REQUEST_METHOD") == "HEAD":
            f.close()
            resp.response = []
        return resp


def wrap(flask_app):
    cfg = flask_app.config
    origin = cfg.get("MODULES_EXT_ORIGIN")
    if not origin:
        return
    host = (urlparse(origin).hostname or "").lower()
    # The app's own address, and other https origins it is served from; not the http dev origins CORS allows.
    frame_ancestors = [cfg.get("FRONTEND_URL") or "", *[o for o in cfg.get("CORS_ORIGINS", []) if o.startswith("https://")]]
    frame_ancestors = list(dict.fromkeys(o.rstrip("/") for o in frame_ancestors if o))
    uploads = (cfg.get("PUBLIC_URL") or cfg["OAUTH_ISSUER"]).rstrip("/") + "/uploads/"
    flask_app.wsgi_app = ExtHost(flask_app.wsgi_app, host, origin, cfg["MODULES_DIR"], uploads, frame_ancestors)
