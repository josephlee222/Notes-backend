"""Uploaded images carry their pixel size, and notes list the sizes of the images they embed, so apps can
reserve each picture's space before it loads (no layout shift)."""
import io

from PIL import Image as PILImage

from app.extensions import db
from app.models import Image, Note
from app.thumbs import backfill_sizes


def _upload(client, h, size=(64, 48), exif_orientation=None):
    buf = io.BytesIO()
    kw = {}
    if exif_orientation:
        exif = PILImage.Exif()
        exif[0x0112] = exif_orientation
        kw["exif"] = exif
    PILImage.new("RGB", size, "orange").save(buf, "JPEG", **kw)
    buf.seek(0)
    r = client.post("/api/uploads", headers=h, data={"file": (buf, "p.jpg")}, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_upload_reports_size(client, user_h):
    j = _upload(client, user_h)
    assert (j["width"], j["height"]) == (64, 48)
    # Rotated a quarter turn by EXIF: width and height are as displayed.
    j = _upload(client, user_h, exif_orientation=6)
    assert (j["width"], j["height"]) == (48, 64)


def test_note_lists_image_sizes(client, user_h):
    a = _upload(client, user_h)
    b = _upload(client, user_h, size=(30, 90))
    content = f"Hi\n\n![]({a['url']})\n![x]({b['url']}?w=320)\n![](https://example.com/z.png)"
    note = client.post("/api/notes", headers=user_h, json={"title": "t", "content": content}).get_json()
    assert note["image_sizes"] == {a["filename"]: [64, 48], b["filename"]: [30, 90]}
    # Sync and list payloads carry them too.
    listed = client.get("/api/notes", headers=user_h).get_json()
    rows = listed if isinstance(listed, list) else listed.get("notes", [])
    assert next(n for n in rows if n["id"] == note["id"])["image_sizes"][a["filename"]] == [64, 48]
    # Removing the images clears them.
    r = client.put(f"/api/notes/{note['id']}", headers=user_h, json={"content": "no pictures"})
    assert r.get_json()["image_sizes"] is None


def test_backfill_measures_older_images(app, client, user_h):
    a = _upload(client, user_h)
    note = client.post("/api/notes", headers=user_h, json={"title": "t", "content": f"![]({a['url']})"}).get_json()
    with app.app_context():
        # Pretend the image was uploaded before sizes were stored.
        img = db.session.get(Image, a["id"])
        img.width = img.height = None
        n = db.session.get(Note, note["id"])
        n.image_sizes_json = None
        before = n.updated_at
        db.session.commit()
        assert backfill_sizes() == 1
        n = db.session.get(Note, note["id"])
        assert n.image_sizes == {a["filename"]: [64, 48]}
        assert n.updated_at == before and n.synced_at > before  # not an edit, but synced again
        assert backfill_sizes() == 0
