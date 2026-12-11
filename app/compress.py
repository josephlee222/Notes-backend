"""Gzip large API answers before they leave the server.

Cloudflare re-compresses for browsers either way, but the hop from this server to Cloudflare carried full
syncs uncompressed (4 MB for 2,000 notes; 0.9 MB at gzip level 1, which costs about 7 ms per MB). Only
JSON over GZIP_MIN_BYTES is compressed, and only for clients that accept gzip.
"""
import gzip

from flask import request


def init_app(app):
    level = app.config["GZIP_LEVEL"]
    min_bytes = app.config["GZIP_MIN_BYTES"]
    if not level:
        return

    @app.after_request
    def gzip_json(resp):
        if (resp.direct_passthrough or resp.status_code < 200 or resp.status_code >= 300
                or resp.mimetype != "application/json" or "Content-Encoding" in resp.headers
                or "gzip" not in request.headers.get("Accept-Encoding", "").lower()):
            return resp
        body = resp.get_data()
        if len(body) < min_bytes:
            return resp
        resp.set_data(gzip.compress(body, level))
        resp.headers["Content-Encoding"] = "gzip"
        resp.vary.add("Accept-Encoding")
        return resp
