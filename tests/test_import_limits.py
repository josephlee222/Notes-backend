"""Importing a zip: nothing in it can take the server down, and nobody else has to wait for it."""
import io
import tracemalloc
import zipfile
from datetime import timedelta

import pytest

from app import transfer
from app.extensions import db
from app.models import Image, Note, utcnow

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def png(size=(8, 8)):
    from PIL import Image as PILImage
    buf = io.BytesIO()
    PILImage.new("RGB", size, "teal").save(buf, "PNG")
    return buf.getvalue()


def packed(files, how=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", how) as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def send(client, h, files, name="e.zip"):
    data = files if isinstance(files, bytes) else packed(files)
    return client.post("/api/import", headers=h, data={"file": (io.BytesIO(data), name)},
                       content_type="multipart/form-data")


def test_zips_that_unpack_to_too_much(client, user_h, monkeypatch):
    bomb = {"notes/a.md": b"a" * 20_000_000}  # 20 KB packed
    r = send(client, user_h, bomb)
    assert r.status_code == 413 and "unpacks" in r.get_json()["error"]
    monkeypatch.setattr(transfer, "MAX_ENTRIES", 3)
    assert send(client, user_h, {f"notes/{i}.md": "x" for i in range(4)}).status_code == 413
    assert send(client, user_h, {f"notes/{i}.md": "x" for i in range(3)}).get_json() == {"imported": 3}
    monkeypatch.setattr(transfer, "MAX_UNPACKED", 1000)
    assert send(client, user_h, {"notes/a.md": "x" * 1001}).status_code == 413


def test_an_entry_that_is_larger_than_it_says(client, user_h):
    data = bytearray(packed({"notes/a.md": b"a" * 20_000_000, "notes/b.md": "fine"}))
    for mark, at in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):  # the size, in both of the entry's headers
        i = data.index(mark) + at
        data[i:i + 4] = (100).to_bytes(4, "little")
    r = send(client, user_h, bytes(data))
    assert r.get_json() == {"imported": 1, "skipped": ["notes/a.md"]}


@pytest.mark.parametrize("name", ["../../etc/x.md", "/etc/x.md", "notes/../../x.md"])
def test_paths_outside_the_zip(client, user_h, name):
    assert send(client, user_h, {name: "x"}).status_code == 400


def test_damaged_and_odd_files_are_skipped_and_named(client, user_h):
    damaged = packed({"notes/a.md": "aaaa", "notes/b.md": "bbbb"}, zipfile.ZIP_STORED).replace(b"aaaa", b"aaab")
    assert send(client, user_h, damaged).get_json() == {"imported": 1, "skipped": ["notes/a.md"]}
    r = send(client, user_h, {"notes/ok.md": "---\ncreated_at: 2024-02-31\n---\n\ntext",
                              "notes/far.md": "---\ncreated_at: '0001-01-01T00:00:00+10:00'\n---\n\ntext",
                              "notes/deep.md": "---\nx: " + "[" * 3000 + "\n---\n\ntext",
                              "notes/long.md": "".join(f"{i} " for i in range(400_000))})
    assert r.get_json() == {"imported": 3, "skipped": ["notes/long.md"]}
    assert send(client, user_h, b"x" * 2_000_001, "x.md").status_code == 413
    assert send(client, user_h, b"not a zip").status_code == 400


def test_a_file_damaged_in_an_unusual_way(client, user_h):
    data = bytearray(packed({"notes/a.md": "abc" * 500, "notes/b.md": "fine"}, zipfile.ZIP_BZIP2))
    at = data.index(b"BZh") + 12
    data[at:at + 20] = b"x" * 20
    assert send(client, user_h, bytes(data)).get_json() == {"imported": 1, "skipped": ["notes/a.md"]}


def test_a_few_lines_of_yaml_stay_small(client, user_h):
    """Lists inside lists, each ten times the one before: 100 million characters once written out."""
    lists = "a0: &a0 [x,x,x,x,x,x,x,x,x,x]\n" + "".join(
        f"a{i}: &a{i} [{','.join([f'*a{i - 1}'] * 10)}]\n" for i in range(1, 7))
    keys = "".join(f"{key}: *a6\n" for key in ("id", "title", "tags", "folder", "pinned", "created_at", "reminder_at"))
    tracemalloc.start()
    try:
        assert send(client, user_h, {"notes/a.md": f"---\n{lists}{keys}---\n\ntext"}).get_json() == {"imported": 1}
        assert tracemalloc.get_traced_memory()[1] < 20_000_000
    finally:
        tracemalloc.stop()


def test_images_follow_the_rules_of_uploads(app, client, user_h):
    files = {"images/p.png": png(), "images/plan.svg": SVG, "images/fake.png": b"<html>", "images/list.txt": "- not a note",
             "notes/a.md": "![](http://h/uploads/p.png) [f](/uploads/plan.svg) /uploads/other.png, /uploads/p.png."}
    assert send(client, user_h, files).get_json() == {"imported": 1}
    with app.app_context():
        rows = {i.original_name: i for i in Image.query}
        assert {n: i.mime_type for n, i in rows.items()} == {
            "p.png": "image/png", "plan.svg": "application/octet-stream", "fake.png": "application/octet-stream",
            "list.txt": "text/plain"}
        assert (rows["p.png"].width, rows["p.png"].height) == (8, 8)
        svg, content = rows["plan.svg"].filename, Note.query.one().content
        png_name = rows["p.png"].filename
        assert content == (f"![](http://h/uploads/{png_name}) [f](/uploads/{svg}) /uploads/other.png, "
                           f"/uploads/{png_name}.")
    r = client.get(f"/uploads/{svg}")
    assert r.mimetype == "application/octet-stream" and r.headers["Content-Disposition"].startswith("attachment")


def test_full_storage_skips_images_and_keeps_the_notes(app, client, admin_h, user_h):
    uid = client.get("/api/auth/me", headers=user_h).get_json()["id"]
    client.patch(f"/api/admin/users/{uid}", headers=admin_h, json={"storage_quota": 10})
    r = send(client, user_h, {"images/p.png": png(), "notes/a.md": "text"})
    assert r.get_json() == {"imported": 1, "skipped": ["images/p.png"]}


def test_the_same_id_twice(app, client, user_h):
    one = "---\nid: 7c9e6679-7425-40de-944b-e07fc1f90ae7\n---\n\ntext"
    assert send(client, user_h, {"notes/a.md": one, "notes/b.md": one}).get_json() == {"imported": 2}


def test_saved_in_batches_with_their_own_time(app, client, user_h, monkeypatch):
    """A long import holds the database for a moment at a time, and a device that syncs in between still gets every
    note the next time it asks."""
    monkeypatch.setattr(transfer, "IMPORT_BATCH", 10)
    start, calls = utcnow(), []

    def now():
        calls.append(1)
        return start + timedelta(minutes=len(calls))
    monkeypatch.setattr(transfer, "utcnow", now)
    commits = []
    from sqlalchemy import event
    with app.app_context():
        engine = db.engine
    event.listen(engine, "commit", lambda c: commits.append(1))
    assert send(client, user_h, {f"notes/{i}.md": f"text {i}" for i in range(35)}).get_json() == {"imported": 35}
    assert len(commits) >= 4
    with app.app_context():
        times = {n.synced_at for n in Note.query}
        assert len(times) == 4 and max(times) - min(times) == timedelta(minutes=3)
