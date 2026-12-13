"""Image thumbnails, SQLite settings and indexes, and MCP request logging/time limits."""
import io
import logging
import os

from PIL import Image

from app.extensions import db


def _upload(client, h, size=(2000, 1500), fmt="PNG", name="pic.png", **save):
    buf = io.BytesIO()
    # A detailed picture, like a photo: big as PNG, much smaller as a resized WebP.
    im = Image.effect_mandelbrot(size, (-2, -1.2, 1, 1.2), 60).convert("RGB")
    im.save(buf, fmt, **save)
    buf.seek(0)
    r = client.post("/api/uploads", headers=h, data={"file": (buf, name)}, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_thumbnails(app, client, user_h):
    img = _upload(client, user_h)
    assert img["thumb_url"].endswith("?w=320") and img["preview_url"].endswith("?w=960")
    path = "/uploads/" + img["filename"]
    thumbs = os.path.join(app.config["UPLOAD_FOLDER"], "thumbs")
    assert sorted(f for f in os.listdir(thumbs) if f.endswith(".webp")) == \
        [f"{img['id']}-320.webp", f"{img['id']}-960.webp"]
    r = client.get(path + "?w=320")
    assert r.status_code == 200 and r.mimetype == "image/webp"
    assert len(r.data) < img["size"] and "immutable" in r.headers["Cache-Control"]
    assert Image.open(io.BytesIO(r.data)).size == (320, 240)
    assert client.get(path + "?w=123").status_code == 400
    assert client.get("/uploads/thumbs/" + f"{img['id']}-320.webp").status_code == 404
    # Deleting the upload deletes its thumbnails.
    assert client.delete(f"/api/uploads/{img['id']}", headers=user_h).status_code == 200
    assert not [f for f in os.listdir(thumbs) if f.startswith(img["id"])]


def test_small_image_serves_original(app, client, user_h):
    img = _upload(client, user_h, size=(4, 4))
    r = client.get("/uploads/" + img["filename"] + "?w=320")
    assert r.status_code == 200 and r.mimetype == "image/png"
    assert os.path.exists(os.path.join(app.config["UPLOAD_FOLDER"], "thumbs", f"{img['id']}-320.webp.skip"))


def test_thumbnail_on_demand_and_backfill(app, client, user_h):
    from app.thumbs import backfill, thumb_path
    img = _upload(client, user_h, size=(1200, 800))
    with app.app_context():
        for w in (320, 960):
            os.remove(thumb_path(img["id"], w))
    r = client.get("/uploads/" + img["filename"] + "?w=960")
    assert r.mimetype == "image/webp"
    with app.app_context():
        assert os.path.exists(thumb_path(img["id"], 960)) and not os.path.exists(thumb_path(img["id"], 320))
        assert backfill() == 1
        assert os.path.exists(thumb_path(img["id"], 320))
        assert backfill() == 0


def test_audio_has_no_thumbs(client, user_h):
    buf = io.BytesIO(b"OggS" + b"\0" * 100)
    r = client.post("/api/uploads", headers=user_h, data={"file": (buf, "a.ogg")}, content_type="multipart/form-data")
    assert r.status_code == 201 and r.get_json()["thumb_url"] is None


def test_sqlite_settings_and_indexes(app):
    from app.worker import optimize_database
    with app.app_context():
        with db.engine.connect() as c:
            assert c.exec_driver_sql("PRAGMA synchronous").scalar() == 1  # NORMAL
            assert c.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            plan = " ".join(str(r) for r in c.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT * FROM notes WHERE user_id = 1 AND synced_at > '2026-01-01'"))
            assert "ix_notes_user_synced" in plan
        optimize_database()


def test_mcp_logs_method_and_times_out(app, client, user_h, caplog):
    import anyio
    from starlette.testclient import TestClient

    from mcp_server.app import build
    from .test_mcp import MCP, pat, rpc

    token = pat(client, user_h)
    with TestClient(build(app), base_url=MCP) as c, caplog.at_level(logging.INFO, logger="notes.mcp.access"):
        rpc(c, token, "tools/call", {"name": "list_labels", "arguments": {}})
    assert any("rpc=tools/call:list_labels" in r.getMessage() for r in caplog.records)

    app.config["MCP_REQUEST_TIMEOUT_SECONDS"] = 0.2
    asgi = build(app)

    async def slow(*a, **k):
        await anyio.sleep(5)
    asgi_inner = asgi.router

    async def go():
        import httpx2
        async with asgi.router.router.lifespan_context(asgi.router):
            original = asgi_inner.router.routes
            # Make every MCP request hang to check the time limit.
            from starlette.routing import Route
            asgi_inner.router.routes = [Route("/mcp", slow, methods=["POST"])] + list(original)
            hc = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=asgi), base_url=MCP)
            r = await hc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            return r
    with caplog.at_level(logging.INFO, logger="notes.mcp.access"):
        r = anyio.run(go)
    assert r.status_code == 504 and r.json()["error"]["message"] == "Request took too long"
    assert any("TIMED OUT" in rec.getMessage() for rec in caplog.records)


def test_thumbnails_after_response(app, client, user_h):
    """Uploads answer before the thumbnails exist; a ?w= request made meanwhile still gets one."""
    from app import thumbs
    app.config["THUMBS_IN_BACKGROUND"] = True
    gate = __import__("threading").Event()
    real = thumbs._make_all_by_id
    thumbs._make_all_by_id = lambda *a: (gate.wait(5), real(*a))
    try:
        img = _upload(client, user_h, size=(1600, 1200))
        with app.app_context():
            assert not os.path.exists(thumbs.thumb_path(img["id"], 960))
        r = client.get("/uploads/" + img["filename"] + "?w=960")  # on demand, while the pool waits
        assert r.mimetype == "image/webp"
        assert Image.open(io.BytesIO(r.data)).size == (960, 720)
        gate.set()
        thumbs._pool.submit(lambda: None).result(5)  # the queued job has run
        with app.app_context():
            assert os.path.exists(thumbs.thumb_path(img["id"], 320))
    finally:
        gate.set()
        thumbs._make_all_by_id = real


def test_jpeg_thumbnail_keeps_orientation(app, client, user_h):
    """Thumbnails of big JPEGs are decoded at reduced scale and still follow the EXIF rotation."""
    from app.thumbs import thumb_path
    im = Image.effect_mandelbrot((2400, 1600), (-2, -1.2, 1, 1.2), 60).convert("RGB")
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate a quarter turn: shown as 1600 x 2400
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90, exif=exif)
    buf.seek(0)
    r = client.post("/api/uploads", headers=user_h, data={"file": (buf, "p.jpg")}, content_type="multipart/form-data")
    img = r.get_json()
    assert (img["width"], img["height"]) == (1600, 2400)
    with app.app_context():
        for w in (320, 960):
            with Image.open(thumb_path(img["id"], w)) as t:
                assert t.size == (w, w * 3 // 2)


def test_jpeg_twice_thumbnail_width(app, client, user_h):
    """A 1920 x 2560 JPEG decodes at half scale to exactly 960 px: that still gets a 960 thumbnail."""
    from app.thumbs import thumb_path
    img = _upload(client, user_h, size=(1920, 2560), fmt="JPEG", name="p.jpg", quality=95)
    with app.app_context():
        for w in (320, 960):
            assert os.path.exists(thumb_path(img["id"], w)), w
            with Image.open(thumb_path(img["id"], w)) as t:
                assert t.size == (w, round(2560 * w / 1920))
