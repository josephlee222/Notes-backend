import os
import uuid

from flask import Blueprint, current_app, jsonify, request, send_from_directory, url_for
from PIL import Image as PILImage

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


def _public_url(filename):
    base = current_app.config.get("PUBLIC_URL")
    if base:
        return f"{base}/uploads/{filename}"
    return url_for("uploads.serve_upload", filename=filename, _external=True)


def _image_dict(img):
    return {
        "kind": "audio" if (img.mime_type or "").startswith("audio/") else "image",
        "id": img.id,
        "url": _public_url(img.filename),
        "filename": img.filename,
        "original_name": img.original_name,
        "mime_type": img.mime_type,
        "size": img.size,
        "created_at": iso(img.created_at),
        "ocr_status": img.ocr_status,
        "ocr_text": img.ocr_text,
    }


@bp.post("/api/uploads")
@login_required
def upload(user):
    file = request.files.get("file")
    if file is None or not file.filename:
        raise APIError("No file provided (use multipart field 'file')")
    head = file.stream.read(16)
    file.stream.seek(0)
    audio_ext = sniff_audio(head)
    if audio_ext:
        ext, mime = audio_ext, AUDIO_TYPES[audio_ext]
    else:
        try:
            with PILImage.open(file.stream) as im:
                fmt = im.format
                im.verify()
        except Exception:
            raise APIError("Unsupported file: upload an image (jpeg, png, gif, webp) or audio "
                           "(webm, ogg, m4a/mp4, mp3, wav)", 415)
        if fmt not in ALLOWED_FORMATS:
            raise APIError("Unsupported image type (jpeg, png, gif, webp only)", 415)
        ext, mime = ALLOWED_FORMATS[fmt]
    image_id = str(uuid.uuid4())
    filename = f"{image_id}.{ext}"
    folder = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename)
    file.stream.seek(0, os.SEEK_END)
    size = file.stream.tell()
    file.stream.seek(0)
    if user.storage_quota is not None and user.storage_used + size > user.storage_quota:
        raise APIError("Storage quota exceeded", 413)
    file.save(path)
    img = Image(
        id=image_id,
        user_id=user.id,
        filename=filename,
        original_name=os.path.basename(file.filename)[:255],
        mime_type=mime,
        size=os.path.getsize(path),
        ocr_status="pending" if (mime.startswith("image/") and current_app.config["OCR_ENABLED"]) else "skipped",
    )
    db.session.add(img)
    db.session.commit()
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
    db.session.delete(img)
    db.session.commit()
    return jsonify({"ok": True})


@bp.get("/uploads/<path:filename>")
def serve_upload(filename):
    resp = send_from_directory(current_app.config["UPLOAD_FOLDER"], filename, max_age=31536000,
                               conditional=True)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    return resp
