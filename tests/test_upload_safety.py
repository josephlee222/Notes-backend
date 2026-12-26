"""Uploaded files never run on this server's address, and a small file can't take its memory."""
import io
import struct

import pytest
from PIL import GifImagePlugin, PngImagePlugin, WebPImagePlugin
from PIL import Image as PILImage

from app import ocr, thumbs
from app.extensions import db
from app.models import Image, PushSubscription

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def flat(size, fmt="PNG", **options):
    buf = io.BytesIO()
    PILImage.new("L", size, 200).save(buf, fmt, **options)
    buf.seek(0)
    return buf


def upload(client, h, body, name, kind=""):
    r = client.post("/api/uploads" + (f"?kind={kind}" if kind else ""), headers=h, content_type="multipart/form-data",
                    data={"file": (body if hasattr(body, "read") else io.BytesIO(body), name)})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


@pytest.mark.parametrize("name", ["plan.svg", "plan.svgz", "page.html", "page.xhtml", "feed.xml", "x.js"])
def test_nothing_that_can_run_opens(app, client, user_h, name):
    up = upload(client, user_h, SVG, name, "file")
    assert up["kind"] == "file" and up["thumb_url"] is None
    with app.app_context():  # and rows from before this rule
        Image.query.filter_by(id=up["id"]).one().mime_type = "image/svg+xml"
        db.session.commit()
    r = client.get(f"/uploads/{up['filename']}")
    assert r.mimetype == "application/octet-stream" and r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Content-Disposition"].startswith("attachment") and r.headers["Content-Security-Policy"] == "sandbox"
    assert client.get("/api/uploads", headers=user_h).get_json()["images"][0]["kind"] == "file"


def test_pictures_sound_and_pdf_open(client, user_h):
    pic = upload(client, user_h, flat((9, 9)), "p.png")
    r = client.get(f"/uploads/{pic['filename']}")
    assert pic["kind"] == "image" and pic["thumb_url"] and r.mimetype == "image/png"
    assert r.headers["Content-Disposition"].startswith("inline")
    assert r.headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
    for body, name, kind, mime in ((b"OggS" + b"\0" * 20, "v.ogg", "audio", "audio/ogg"),
                                   (b"fLaC" + b"\0" * 20, "v.flac", "audio", "audio/flac"),
                                   (b"%PDF-1.4", "d.pdf", "file", "application/pdf")):
        up = upload(client, user_h, body, name, "file")
        r = client.get(f"/uploads/{up['filename']}")
        assert up["kind"] == kind and r.mimetype == mime
        assert r.headers["Content-Disposition"].startswith("inline") and "Content-Security-Policy" not in r.headers


@pytest.mark.parametrize("fmt", ["PNG", "WEBP", "GIF"])
def test_huge_pictures_are_kept_but_not_decoded(app, client, user_h, monkeypatch, fmt):
    body = flat((9000, 9000), fmt)  # 81 million pixels in under 200 KB
    decoded = []
    for plugin in (PngImagePlugin.PngImageFile, WebPImagePlugin.WebPImageFile, GifImagePlugin.GifImageFile):
        monkeypatch.setattr(plugin, "load", lambda im: decoded.append(im.size))
    up = upload(client, user_h, body, "map.img")
    assert (up["width"], up["height"]) == (9000, 9000)
    assert client.get(f"/uploads/{up['filename']}?w=320").mimetype == f"image/{fmt.lower()}"  # the original
    with app.app_context():
        path = f"{app.config['UPLOAD_FOLDER']}/{up['filename']}"
        with pytest.raises(ValueError, match="too large"):
            ocr.extract_text(path)
    assert not decoded


def test_formats_that_decode_when_opened_arent_opened(client, user_h, monkeypatch):
    """Pillow decodes the picture inside an .ico as soon as it opens the file."""
    png = flat((9000, 9000)).read()
    ico = struct.pack("<HHH4B2H2I", 0, 1, 1, 0, 0, 0, 0, 1, 32, len(png), 22) + png
    decoded = []
    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", lambda im: decoded.append(im.size))
    up = upload(client, user_h, ico, "favicon.ico", "file")
    assert up["kind"] == "file" and up["size"] == len(ico)
    client.get(f"/uploads/{up['filename']}?w=320")
    assert not decoded


def test_huge_jpegs_are_decoded_at_a_smaller_scale(client, user_h, monkeypatch):
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 5_000_000)
    up = upload(client, user_h, flat((4000, 3000), "JPEG"), "photo.jpg")
    r = client.get(f"/uploads/{up['filename']}?w=320")
    assert r.mimetype == "image/webp"
    assert PILImage.open(io.BytesIO(r.data)).size == (320, 240)
    # A progressive one has to be in memory whole, whatever the scale.
    up = upload(client, user_h, flat((4000, 3000), "JPEG", progressive=True), "photo.jpg")
    assert client.get(f"/uploads/{up['filename']}?w=320").mimetype == "image/jpeg"


# ---- push addresses ------------------------------------------------------------------------------------------------

def test_push_addresses_must_be_public(app, client, user_h):
    app.config["PUSH_ALLOW_PRIVATE"] = False

    def subscribe(endpoint):
        return client.post("/api/push/subscribe", headers=user_h, json={"subscription": {
            "endpoint": endpoint, "keys": {"p256dh": "a", "auth": "b"}}})
    for bad in ("http://1.1.1.1/x", "https://127.0.0.1/x", "https://10.1.2.3:8443/x", "https://localhost/x",
                "https://[::1]/x", "https://1.1.1.1/" + "x" * 2048, 5, ["https://1.1.1.1/"]):
        assert subscribe(bad).status_code == 400, bad
    assert subscribe("https://1.1.1.1/abc").status_code == 201
    assert subscribe("https://push.example/abc").status_code == 201  # can't be looked up now: no reason to refuse it
    with app.app_context():
        assert PushSubscription.query.count() == 2


def test_a_database_connection_for_every_thread(app):
    """SQLAlchemy's default stops at 15 connections; the 16th of WEB_THREADS would wait up to 30 seconds."""
    with app.app_context():
        open_ones = [db.engine.connect() for _ in range(40)]
        for c in open_ones:
            c.close()
