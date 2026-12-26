import mimetypes
import os
import re
from urllib.parse import quote

from flask import Blueprint, current_app, jsonify, request, send_from_directory, url_for

from .extensions import db
from .models import Image, iso
from .utils import APIError, login_required

bp = Blueprint("uploads", __name__)

# Pillow format -> (extension, mime type)
ALLOWED_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "GIF": ("gif", "image/gif"),
    "WEBP": ("webp", "image/webp"),
}


AUDIO_TYPES = {
    "webm": "audio/webm", "ogg": "audio/ogg", "m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav",
}


def sniff_audio(head):
    """Identify an audio container from its first bytes. Returns an extension or None."""
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if head.startswith(b"OggS"):
        return "ogg"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "m4a"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    return None


# The only types a browser may open on this server's own address; everything else is always downloaded. SVG and HTML
# must never be here: they can run scripts.
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif", "image/bmp"}
INLINE_TYPES = {*IMAGE_TYPES, *AUDIO_TYPES.values(), "audio/aac", "audio/flac", "application/pdf"}
EXT_RE = re.compile(r"^[a-z0-9]{2,5}$")


def file_type(original_name, head):
    """(extension, mime type) for an attachment that isn't an image or audio."""
    if head.startswith(b"%PDF"):
        return "pdf", "application/pdf"
    ext = os.path.splitext(original_name or "")[1].lower().lstrip(".")
    if not EXT_RE.match(ext) or ext in ("jpg", "jpeg", "png", "gif", "webp", "webm", "ogg", "m4a", "mp3", "wav", "pdf",
                                        "html", "htm", "svg", "svgz", "xhtml", "xml", "js", "mjs"):
        # Don't let a name claim a media type the content isn't, or a type browsers would run.
        ext = "bin"
    mime = mimetypes.guess_type(f"x.{ext}")[0] or "application/octet-stream"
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


def _image_dict(img):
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
        "ocr_status": img.ocr_status,
        "ocr_text": img.ocr_text,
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
    head = file.stream.read(16)
    file.stream.seek(0)
    if sniff_audio(head):
        require(user, "media")  # voice notes
    img = save_upload(user, file.stream, file.filename, allow_files=as_file)
    return jsonify(_image_dict(img)), 201


@bp.get("/api/uploads")
@login_required
def list_uploads(user):
    imgs = user.images.order_by(Image.created_at.desc()).all()
    return jsonify({"images": [_image_dict(i) for i in imgs]})


@bp.get("/api/uploads/<image_id>")
@login_required
def get_upload(user, image_id):
    img = db.session.get(Image, image_id)
    if img is None or img.user_id != user.id:
        raise APIError("Image not found", 404)
    return jsonify(_image_dict(img))


@bp.delete("/api/uploads/<image_id>")
@login_required
def delete_upload(user, image_id):
    img = db.session.get(Image, image_id)
    if img is None or img.user_id != user.id:
        raise APIError("Image not found", 404)
    path = os.path.join(current_app.config["UPLOAD_FOLDER"], img.filename)
    if os.path.exists(path):
        os.remove(path)
    from .thumbs import remove_all
    remove_all(img)
    db.session.delete(img)
    db.session.commit()
    return jsonify({"ok": True})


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
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    # Public, unguessable URLs: let the app's PDF viewer fetch them.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp
