"""Serves custom modules' files on their own origin (MODULES_EXT_ORIGIN, e.g. notes-ext.cat2.link).

Coolify routes every domain of the app to gunicorn, so requests for that host arrive here like the API's (the same
way as mcp_proxy.py). Paths are /<module id>/<version>/<stamp>/<file>, where the stamp says which package the version was
installed from, so that a file may be kept for good; only installed versions exist on disk. A page that is still open from
before a version was replaced, or before addresses had a stamp, gets the files that are there now. A separate
origin keeps a module away from the app's storage and its sign-in token; the headers keep each module to its own
files, pictures uploaded to Notes and the hosts its module.json declares, and let only the app frame it.
/_try/<token>/<file> is a package that an admin tries without installing it (tries.py), kept to its own files alone.

That holds back mistakes and nosy libraries, not a module that means harm: one that may read notes can still pass them
on (browsers don't let a page switch WebRTC off yet, and a picture's address can be written into a note). So the apps
tell people to use only modules they trust; don't promise more anywhere.
"""
import os
import re
from urllib.parse import urlparse

from werkzeug.security import safe_join
from werkzeug.wrappers import Response
from werkzeug.wsgi import wrap_file

from . import FILE_TYPES, ID_RE, VERSION_RE, installed, optional, stamp, tries

PATH_RE = re.compile(rf"/({ID_RE.pattern})/([^/]{{1,40}})/(?:([0-9a-f]{{12}})/)?(.*)")
TRY_RE = re.compile(rf"/{tries.FOLDER}/([0-9a-f]{{32}})/(.*)")
COMMON = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), display-capture=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    # Module pages run in frames without an origin (sandbox without allow-same-origin), so their own module
    # scripts, fonts and fetches are cross-origin requests from "null". The files are public anyway.
    "Access-Control-Allow-Origin": "*",
}


def module_csp(own, frame_ancestors, manifest, network=(), uploads=None, trying=False):
    """The policy for one module's pages: its own files only (`own`, the address they are under), plus the hosts it may
    connect to and, for pictures, the ones uploaded to Notes (`uploads`, the address they are under). WebAssembly runs, eval()
    doesn't. A page without an origin can't start a worker from an address, so workers come from a blob: (which keeps to this
    policy too). A module that has the packages permission, or may ask for it, may also run scripts from a blob:, to try the
    module that is being made in a frame of its own inside the page (which has no origin either, and keeps to this policy).
    trying: the address alone must be enough to have no origin, in a tab as well as in the app's frame."""
    makes_modules = "packages" in [*manifest.get("permissions", []), *optional(manifest)]
    hosts = "".join(f" {host}" for host in network)
    return "; ".join([
        "default-src 'none'",
        f"script-src {own} 'wasm-unsafe-eval'" + (" blob:" if makes_modules else ""),
        f"style-src {own} 'unsafe-inline'",
        f"img-src {own} data: blob:" + (f" {uploads}" if uploads else "") + hosts,
        f"font-src {own} data:",
        f"media-src {own} blob:",
        f"connect-src {own}{hosts}",
        f"worker-src {own} blob:",
        "frame-src 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "webrtc 'block'",  # in the standard; browsers that don't know it yet pass it over
        *(["sandbox allow-scripts allow-forms"] if trying else []),  # as the app's frames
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

    def __call__(self, environ, start_response):
        host = (environ.get("HTTP_HOST") or "").split(":")[0].lower()
        if host != self.host:
            return self.app(environ, start_response)
        return self.serve(environ)(environ, start_response)

    def _plain(self, status, text):
        return Response(text + "\n", status=status, headers={**COMMON, "Content-Type": "text/plain; charset=utf-8",
                                                               "Cache-Control": "no-store"})

    def serve(self, environ):
        if environ.get("REQUEST_METHOD") not in ("GET", "HEAD"):
            return self._plain(405, "Method not allowed")
        path = environ.get("PATH_INFO") or ""
        if m := PATH_RE.fullmatch(path):
            return self._installed(environ, *m.groups())
        if m := TRY_RE.fullmatch(path):
            return self._tried(environ, *m.groups())
        return self._plain(404, "Notes modules")

    def _installed(self, environ, module_id, version, asked, rel):
        folder = safe_join(self.modules_dir, module_id, version) if VERSION_RE.fullmatch(version) else None
        manifest = folder and installed(folder)
        found = manifest and self._open(folder, rel or manifest.get("entry", "index.html"))
        if not found:
            return self._plain(404, "Not found")
        # What is at the address of a package never changes. Any other address (an open page from before this one was
        # installed) may lead to another package tomorrow, so nobody may keep what is there now. (The second look is for
        # a package that took the folder before the file was opened.)
        final = asked == stamp(manifest) and installed(folder) == manifest
        if found[1] == ".html":
            # Kept for a few minutes in the browser only, so a note with many of a module's code blocks asks once
            # (a removed module is gone from the app at once either way). no-transform keeps Cloudflare
            # from rewriting them (Rocket Loader, the analytics beacon): the page's CSP would block what it adds,
            # and Rocket Loader stops the module's own scripts from running.
            keep = "private, max-age=300, no-transform" if final else "no-store, no-transform"
        else:
            keep = "public, max-age=31536000, immutable" if final else "no-store"
        return self._send(environ, *found, keep, module_csp(f"{self.origin}/{module_id}/{version}/", self.frame_ancestors,
                                                           manifest, manifest.get("network", []), self.uploads))

    def _tried(self, environ, token, rel):
        folder = safe_join(self.modules_dir, tries.FOLDER, token)
        manifest = installed(folder)
        found = manifest and self._open(folder, rel or manifest["entry"])
        if not found:
            return self._plain(404, "Not found")
        keep = "private, max-age=300, no-transform" if found[1] == ".html" else f"private, max-age={tries.KEEP_SECONDS}"
        return self._send(environ, *found, keep, module_csp(f"{self.origin}/{tries.FOLDER}/{token}/", self.frame_ancestors, manifest,
                                                           trying=True))

    def _open(self, folder, rel):
        """(the file, its ending), or None when there is none to give out."""
        ext = os.path.splitext(rel)[1].lower()
        path = safe_join(folder, *rel.split("/"))
        if ext not in FILE_TYPES or not path or not os.path.isfile(path):
            return None
        if os.path.relpath(path, folder) == "module.json":  # (also when it is asked for as ./module.json)
            return None
        try:
            return open(path, "rb"), ext
        except OSError:  # undone, removed or replaced at this very moment
            return None

    def _send(self, environ, f, ext, keep, csp):
        headers = {**COMMON, "Content-Type": FILE_TYPES[ext], "Cache-Control": keep, "Content-Security-Policy": csp,
                   "Content-Length": str(os.fstat(f.fileno()).st_size)}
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
