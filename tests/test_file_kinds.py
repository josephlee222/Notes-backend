"""What the server takes a file for: the files here have the real beginnings, whatever their names say."""
import base64
import io
import struct

import pytest
from PIL import Image as PILImage

from app.extensions import db
from app.models import Image
from app.uploads import sniff_audio

from .test_mcp import call, mcp_client, pat  # noqa: F401 (fixture)
from .test_upload_safety import upload


def picture(fmt, size=(64, 48), **options):
    buf = io.BytesIO()
    PILImage.effect_noise(size, 60).convert("RGB").save(buf, fmt, **options)
    return buf.getvalue()


def mp4(*brands):
    names = b"".join(b.encode() for b in brands)
    return struct.pack(">I", len(names) + 12) + b"ftyp" + names[:4] + b"\0\0\2\0" + names[4:] + b"\0\0\0\x08free" + b"\1" * 400


def matroska(doc_type, codec):
    """An EBML header, then the description of one track."""
    return (b"\x1a\x45\xdf\xa3\x93\x42\x82" + bytes([0x80 + len(doc_type)]) + doc_type + b"\x18\x53\x80\x67" + b"\0" * 60
            + b"\x16\x54\xae\x6b\xae\x86" + bytes([0x80 + len(codec)]) + codec + b"\0" * 200)


def two_pictures():
    """A JPEG with a second one inside, as phones and cameras make them."""
    return picture("MPO", (1200, 900), save_all=True, append_images=[PILImage.new("RGB", (300, 200))])


MP3 = b"\xff\xfb\x90\x64" + b"\0" * 400
TIFF = picture("TIFF")
VIDEO = matroska(b"webm", b"V_VP9")
FILES = [  # name, body, kind, ending
    ("holiday.mp4", mp4("isom", "iso2", "mp41"), "file", "mp4"),
    ("IMG_0002.MOV", mp4("qt  "), "file", "mov"),
    ("film.mkv", matroska(b"matroska", b"V_MPEG4/ISO/AVC"), "file", "mkv"),
    ("screen.webm", VIDEO, "file", "webm"),
    ("IMG_0001.HEIC", mp4("heic", "mif1", "heic"), "file", "heic"),
    ("prices.txt", "name,price\nTea,3".encode("utf-16"), "file", "txt"),  # Notepad's and Excel's "Unicode"
    ("prices.csv", b"\xff\xfe" + "p\n".encode("utf-16-le"), "file", "csv"),
    ("scan.tiff", TIFF, "file", "tiff"),
    ("photo.avif", picture("AVIF"), "image", "avif"),
    ("broken.avif", mp4("avif", "mif1"), "file", "avif"),
    ("old.bmp", picture("BMP"), "image", "bmp"),
    ("IMG_2210.JPG", two_pictures(), "image", "jpg"),
    ("song.mp3", MP3, "audio", "mp3"),
    ("song.mp3", b"ID3\4\0\0\0\0\0\0" + MP3, "audio", "mp3"),
    ("memo.m4a", mp4("M4A ", "isom"), "audio", "m4a"),
    ("voice.webm", matroska(b"webm", b"A_OPUS"), "audio", "webm"),
    ("clip.aac", b"\xff\xf1\x50\x80" + b"\0" * 100, "audio", "aac"),
    ("talk.opus", b"OggS" + b"\0" * 100, "audio", "ogg"),
    ("film.ogv", b"OggS" + b"\0" * 100, "file", "ogv"),
    ("not-really.mp3", b"MZ" + b"\0" * 100, "file", "bin"),
]


@pytest.mark.parametrize("name, body, kind, ending", FILES, ids=[f"{f[0]}-{i}" for i, f in enumerate(FILES)])
def test_an_attachment_keeps_what_it_is(client, user_h, name, body, kind, ending):
    up = upload(client, user_h, body, name, "file")
    assert (up["kind"], up["filename"].rsplit(".", 1)[1], up["original_name"]) == (kind, ending, name)
    r = client.get(f"/uploads/{up['filename']}?download=1")
    assert r.data == body
    assert r.headers["Content-Disposition"] == f"attachment; filename*=UTF-8''{name}"
    opened = client.get(f"/uploads/{up['filename']}").headers["Content-Disposition"]
    assert opened.startswith("attachment" if kind == "file" else "inline")
    assert (up["thumb_url"] is None) == (kind != "image")


@pytest.mark.parametrize("name, body", [
    ("recording.m4a", mp4("iso5", "iso6", "mp41")), ("recording.m4a", mp4("3gp4")), ("memo.mp4", mp4("isom")),
    ("recording.webm", matroska(b"webm", b"A_OPUS")), ("a.mp3", MP3), ("a.aac", b"\xff\xf9\x50\x80" + b"\0" * 100)])
def test_recordings_are_sound_whatever_their_brand(client, user_h, name, body):
    assert upload(client, user_h, body, name)["kind"] == "audio"


@pytest.mark.parametrize("brand", ["heic", "heix", "mif1", "avif", "avis", "qt  "])
def test_photos_and_videos_are_never_taken_for_a_recording(app, client, user_h, brand):
    r = client.post("/api/uploads", headers=user_h, data={"file": (io.BytesIO(mp4(brand)), "photo.heic")})
    assert r.status_code == 415
    with app.app_context():
        assert Image.query.count() == 0


def test_mp3_frames():
    for head in (b"\xff\xfb\x90\x64", b"\xff\xf3\x40\xc0", b"\xff\xfd\x80\x04"):
        assert sniff_audio(head) == "mp3"
    for head in (b"\xff\xfe\x70\x00", b"\xff\xfe\x90\x64", b"\xff\xfb\xf0\x64", b"\xff\xfb\x9c\x64", b"\xff\xeb\x90\x64",
                 b"\xff\xff\xff\xff", b"\xff\xfb"):
        assert sniff_audio(head) is None


def test_a_video_needs_attachments_and_a_song_voice_notes(client, user_h):
    def tries(name, body, kind="?kind=file"):
        return client.post(f"/api/uploads{kind}", headers=user_h, data={"file": (io.BytesIO(body), name)}).status_code
    client.put("/api/modules/media", headers=user_h, json={"enabled": False})
    assert tries("holiday.mp4", FILES[0][1]) == tries("IMG_0001.HEIC", FILES[4][1]) == tries("prices.txt", FILES[5][1]) == 201
    assert tries("song.mp3", MP3) == 403
    client.put("/api/modules/media", headers=user_h, json={"enabled": True})
    client.put("/api/modules/attachments", headers=user_h, json={"enabled": False})
    assert tries("holiday.mp4", FILES[0][1]) == 403
    assert tries("song.mp3", MP3, "") == 201


def test_a_jpeg_with_a_second_picture_inside_is_a_photo(client, user_h):
    for kind in ("", "file"):
        up = upload(client, user_h, two_pictures(), "IMG_2210.JPG", kind)
        assert (up["mime_type"], up["width"], up["height"]) == ("image/jpeg", 1200, 900)
        r = client.get(f"/uploads/{up['filename']}?w=320")
        assert r.mimetype == "image/webp" and PILImage.open(io.BytesIO(r.data)).size == (320, 240)


def test_files_stored_wrongly_before_go_on_as_they_are(app, client, user_h):
    """A video that became a voice note stays one, and can be downloaded under its own name."""
    up = upload(client, user_h, FILES[0][1], "holiday.mp4", "file")
    with app.app_context():
        Image.query.filter_by(id=up["id"]).one().mime_type = "audio/mp4"
        db.session.commit()
    r = client.get(f"/uploads/{up['filename']}", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.mimetype == "audio/mp4" and r.data == FILES[0][1][:10]
    assert client.get("/api/uploads", headers=user_h).get_json()["images"][0]["kind"] == "audio"
    assert "holiday.mp4" in client.get(f"/uploads/{up['filename']}?download=1").headers["Content-Disposition"]


def test_what_a_reader_on_another_address_may_see(client, user_h):
    """The app's PDF viewer reads long files in pieces."""
    up = upload(client, user_h, b"%PDF-1.4" + b" " * 100, "d.pdf", "file")
    r = client.get(f"/uploads/{up['filename']}", headers={"Range": "bytes=0-9", "Origin": "https://notes.cat2.link"})
    assert r.status_code == 206 and r.headers["Content-Range"] == "bytes 0-9/108"
    assert r.headers.get_all("Access-Control-Expose-Headers") == ["Content-Length, Accept-Ranges, Content-Range"]
    assert r.headers.get_all("Access-Control-Allow-Origin") == ["*"]


def test_ai_apps_send_pictures_only(client, user_h, mcp_client):  # noqa: F811
    token = pat(client, user_h)

    def send(body):
        return call(mcp_client, token, "upload_image", data_base64=base64.b64encode(body).decode())
    text, error = send(two_pictures())
    assert not error and "Embed it" in text
    for body in (FILES[4][1], picture("AVIF"), MP3):
        text, error = send(body)
        assert error and "Only PNG" in text
