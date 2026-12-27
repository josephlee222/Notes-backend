import logging
import mimetypes
import os
import re
from urllib.parse import quote

from flask import Blueprint, current_app, jsonify, request, send_from_directory, url_for

from .extensions import db
from .models import Image, iso
from .utils import APIError, login_required

bp = Blueprint("uploads", __name__)
log = logging.getLogger(__name__)

# Pillow format -> (extension, mime type). MPO: a JPEG with more pictures behind the one it shows (depth, HDR, a preview).
ALLOWED_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "MPO": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "GIF": ("gif", "image/gif"),
    "WEBP": ("webp", "image/webp"),
}
# Browsers show these too. Only taken as attachments: the apps make a JPEG of a picture before they send it as one.
ATTACHED_FORMATS = {**ALLOWED_FORMATS, "AVIF": ("avif", "image/avif"), "BMP": ("bmp", "image/bmp")}


AUDIO_TYPES = {
    "webm": "audio/webm", "ogg": "audio/ogg", "m4a": "audio/mp4", "mp3": "audio/mpeg", "aac": "audio/aac",
    "wav": "audio/wav",
}
# The endings of sound files.
AUDIO_NAMES = {*AUDIO_TYPES, "weba", "oga", "opus", "m4b"}
HEAD_BYTES = 4096  # how much of a file's start is looked at
# What an MP4-like file says it is (its first brand) when it holds a photo or a QuickTime video, never just sound.
PICTURE_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis", b"qt  "}
VIDEO_TRACK = re.compile(rb"V_(VP|AV1|MPEG|THEORA)")  # the name of a video codec in a WebM or Matroska file


def sniff_audio(head):
    """Identify an audio container from its first bytes. Returns an extension or None. (Videos in the same containers
    look like this too; see sound_in.)"""
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if head.startswith(b"OggS"):
        return "ogg"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return None if head[8:12] in PICTURE_BRANDS else "m4a"
    if head.startswith(b"ID3"):
        return "mp3"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if len(head) >= 3 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:
            return "aac"
        # An MPEG frame of layer II or III with a version, bitrate and sample rate that exist. FF FE is how a text saved
        # as UTF-16 starts; as sound it would be layer I, which nobody has files of.
        if (head[1] & 0xE0 == 0xE0 and head[1] & 0x18 != 0x08 and head[1] & 0x06 in (0x02, 0x04)
                and head[2] & 0xF0 != 0xF0 and head[2] & 0x0C != 0x0C):
            return "mp3"
    return None


def _ending(name):
    return os.path.splitext(name or "")[1].lower().lstrip(".")


def sound_in(head, name, attached):
    """The extension of the sound file that starts with head, or None. A file added as an attachment only counts as sound
    when its name says so as well: a video starts the same way, and would become a voice note without a picture."""
    ext = sniff_audio(head)
    if ext and attached and (_ending(name) not in AUDIO_NAMES or (ext == "webm" and VIDEO_TRACK.search(head))):
        return None
    return ext


# The only types a browser may open on this server's own address; everything else is always downloaded. SVG and HTML
# must never be here: they can run scripts.
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif", "image/bmp"}
INLINE_TYPES = {*IMAGE_TYPES, *AUDIO_TYPES.values(), "audio/flac", "application/pdf"}
EXT_RE = re.compile(r"^[a-z0-9]{2,5}$")
MAX_DELETE = 1000  # uploads deleted in one request


def file_type(original_name, head):
    """(extension, mime type) for an attachment that isn't an image or audio."""
    if head.startswith(b"%PDF"):
        return "pdf", "application/pdf"
    ext = _ending(original_name)
    if ext == "webm" and sniff_audio(head) == "webm":
        return ext, "video/webm"
    if not EXT_RE.match(ext) or ext in AUDIO_NAMES or ext in ("jpg", "jpeg", "png", "gif", "webp", "pdf", "html", "htm",
                                                             "svg", "svgz", "xhtml", "xml", "js", "mjs"):
        # Don't let a name claim a media type the content isn't, or a type browsers would run.
        ext = "bin"
    mime = mimetypes.guess_type(f"x.{ext}")[0]
    if not mime or mime in IMAGE_TYPES:  # named like a picture, but Pillow couldn't read it as one
        mime = "application/octet-stream"
    return ext, mime[:64]


def kind_of(mime):
    """How apps show an upload: as a picture, in the sound player, or as a file to download."""
    if mime in IMAGE_TYPES:
        return "image"
    if mime in INLINE_TYPES and mime.startswith("audio/"):
        return "audio"
    return "file"


def _public_url(filename):
    base = current_app.config.get("PUBLIC_URL")
    if base:
        return f"{base}/uploads/{filename}"
    return url_for("uploads.serve_upload", filename=filename, _external=True)


def _image_dict(img, ocr=True):
    url = _public_url(img.filename)
    kind = kind_of(img.mime_type)
    is_image = kind == "image"
    return {
        "kind": kind,
        "id": img.id,
        "url": url,
        # Resized WebP versions (the original is served if resizing wouldn't help).
        "thumb_url": f"{url}?w=320" if is_image else None,
        "preview_url": f"{url}?w=960" if is_image else None,
        "filename": img.filename,
        "original_name": img.original_name,
        "mime_type": img.mime_type,
        "size": img.size,
        # Pixel size as displayed, so apps can reserve the picture's space before it loads.
        "width": img.width or None,
        "height": img.height or None,
        "created_at": iso(img.created_at),
        # Since when nothing has used it, as far as the last nightly look could tell (app/file_uses.py).
        "orphaned_at": iso(img.orphaned_at),
        "ocr_status": img.ocr_status,
        "ocr_text": img.ocr_text if ocr else None,
    }


@bp.post("/api/uploads")
@login_required
def upload(user):
    from .services.notes import save_upload

    file = request.files.get("file")
    if file is None or not file.filename:
        raise APIError("No file provided (use multipart field 'file')")
    from .modules import require
    # Images and recordings, and any other file when the app asks for an attachment (?kind=file).
    as_file = request.args.get("kind") == "file"
    if as_file:
        require(user, "attachments")
    head = file.stream.read(HEAD_BYTES)
    file.stream.seek(0)
    if sound_in(head, file.filename, as_file):
        require(user, "media")  # voice notes
    img = save_upload(user, file.stream, file.filename, allow_files=as_file)
    return jsonify(_image_dict(img)), 201


@bp.get("/api/uploads")
@login_required
def list_uploads(user):
    """Everything this person uploaded, newest first. ?uses=1 is for a page that shows where each file is used and lets
    people delete some: with `used_in`, without the text read from pictures, and with what the storage is about."""
    from .file_uses import delete_on, where_used

    imgs = user.images.order_by(Image.created_at.desc())
    if request.args.get("uses") != "1":
        return jsonify({"images": [_image_dict(i) for i in imgs]})
    imgs = imgs.options(db.defer(Image.ocr_text)).all()
    used_in = where_used(user, imgs)
    light = ("id", "kind", "url", "thumb_url", "filename", "original_name", "mime_type", "size", "created_at",
             "orphaned_at")
    return jsonify({
        "images": [{**{k: v for k, v in _image_dict(i, ocr=False).items() if k in light},
                    "used_in": used_in[i.id], "delete_on": None if used_in[i.id] else iso(delete_on(i))} for i in imgs],
        "storage_used": user.storage_used, "storage_quota": user.storage_quota,
        "unused_files_days": current_app.config["UNUSED_FILES_DAYS"],
    })


@bp.get("/api/uploads/<image_id>")
@login_required
def get_upload(user, image_id):
    img = db.session.get(Image, image_id)
    if img is None or img.user_id != user.id:
        raise APIError("Image not found", 404)
    return jsonify(_image_dict(img))


def remove_files(files):
    """Remove uploads from the disk, with their thumbnails, once their rows are gone. files: things with the id and
    filename of one."""
    from .thumbs import remove_all

    for f in files:
        path = os.path.join(current_app.config["UPLOAD_FOLDER"], f.filename)
        try:
            if os.path.exists(path):
                os.remove(path)
            remove_all(f)
        except OSError:  # nothing in the database names it any more, so the log has to
            log.exception("A deleted upload's file could not be removed: %s", f.filename)


def _delete(user, ids):
    """Delete these uploads of the person's. Returns the ids of those there were."""
    imgs = db.session.query(Image.id, Image.filename).filter(Image.user_id == user.id, Image.id.in_(ids)).all()
    Image.query.filter(Image.id.in_([i.id for i in imgs])).delete()
    db.session.commit()
    remove_files(imgs)
    return [i.id for i in imgs]


@bp.delete("/api/uploads/<image_id>")
@login_required
def delete_upload(user, image_id):
    if not _delete(user, [image_id]):
        raise APIError("Image not found", 404)
    return jsonify({"ok": True})


@bp.post("/api/uploads/delete")
@login_required
def delete_uploads(user):
    """Delete several at once: {ids} -> {deleted: [ids], storage_used}. Ids that aren't there (any more) are skipped."""
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list) or len(ids) > MAX_DELETE or not all(isinstance(i, str) for i in ids):
        raise APIError(f"ids must be a list of at most {MAX_DELETE} upload ids")
    return jsonify({"deleted": _delete(user, ids), "storage_used": user.storage_used})


@bp.get("/uploads/<path:filename>")
def serve_upload(filename):
    """An uploaded file. ?w=320 or ?w=960 serves a resized WebP copy of an image instead (made on first
    request if needed), or the original when resizing wouldn't help."""
    from .thumbs import WIDTHS, make_thumb, thumb_dir
    folder = current_app.config["UPLOAD_FOLDER"]
    width = request.args.get("w", type=int)
    if width is not None and "/" not in filename:
        if width not in WIDTHS:
            raise APIError(f"w must be one of {', '.join(map(str, WIDTHS))}")
        img = Image.query.filter_by(filename=filename).first()
        path = make_thumb(img, width) if img is not None else None
        if path:
            resp = send_from_directory(thumb_dir(), os.path.basename(path), max_age=31536000, conditional=True,
                                       mimetype="image/webp")
            return _upload_headers(resp)
    if filename.startswith("thumbs/"):
        raise APIError("Not found", 404)
    img = Image.query.filter_by(filename=filename).first() if "/" not in filename else None
    mime = img.mime_type if img is not None else None
    if mime in INLINE_TYPES and not request.args.get("download"):
        resp = send_from_directory(folder, filename, max_age=31536000, conditional=True, mimetype=mime)
        if mime in IMAGE_TYPES:  # not on sound and PDFs, which browsers don't open under it
            resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    else:
        # Attachments (and anything we can't vouch for) download instead of opening on this origin.
        name = (img.original_name if img is not None else None) or filename
        resp = send_from_directory(folder, filename, max_age=31536000, conditional=True,
                                   mimetype=mime if mime in INLINE_TYPES else "application/octet-stream")
        resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
        resp.headers["Content-Security-Policy"] = "sandbox"
    return _upload_headers(resp)


def _upload_headers(resp):
    # s-maxage: Cloudflare asks again after a day, or a deleted file would stay online there for the whole year.
    resp.headers["Cache-Control"] = "public, max-age=31536000, s-maxage=86400, immutable"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    # Public, unguessable URLs: let the app's PDF viewer fetch them.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Expose-Headers"] = "Content-Length, Accept-Ranges, Content-Range"
    return resp
