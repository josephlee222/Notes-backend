"""Resized WebP copies of uploaded images, for lists and previews.

Thumbnails live in UPLOAD_FOLDER/thumbs/<image id>-<width>.webp. They are made when an image is uploaded,
on first request (?w=320 or ?w=960 on the upload URL) and by the slow worker for older images. They can
always be rebuilt from the original, so backups skip them and they don't count towards storage quotas.
"""
import logging
import os
import threading

from flask import current_app

log = logging.getLogger(__name__)

WIDTHS = (320, 960)
QUALITY = 80
_locks = {}
_locks_guard = threading.Lock()


def thumb_dir():
    return os.path.join(current_app.config["UPLOAD_FOLDER"], "thumbs")


def thumb_name(image_id, width):
    return f"{image_id}-{width}.webp"


def thumb_path(image_id, width):
    return os.path.join(thumb_dir(), thumb_name(image_id, width))


def _lock(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def make_thumb(img, width):
    """Create (if needed) the WebP thumbnail of img at width. Returns its path, or None to serve the
    original instead: not an image, animated, already small, or unreadable."""
    from PIL import Image as PILImage
    from PIL import ImageOps

    if width not in WIDTHS or not (img.mime_type or "").startswith("image/"):
        return None
    out = thumb_path(img.id, width)
    if os.path.exists(out):
        return out
    skip = out + ".skip"  # remembers "serve the original", so it isn't retried on every request
    if os.path.exists(skip):
        return None
    src = os.path.join(current_app.config["UPLOAD_FOLDER"], img.filename)
    if not os.path.exists(src):
        return None
    with _lock(out):
        if os.path.exists(out):
            return out
        try:
            with PILImage.open(src) as im:
                if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                    return _skip(skip)  # keep animations as they are
                im = ImageOps.exif_transpose(im)
                if im.width <= width:
                    return _skip(skip)  # already small enough: no upscaling, the original is fine
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() or "transparency" in im.info else "RGB")
                if im.width > width:
                    im = im.resize((width, max(1, round(im.height * width / im.width))), PILImage.LANCZOS)
                os.makedirs(thumb_dir(), exist_ok=True)
                tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"
                im.save(tmp, "WEBP", quality=QUALITY, method=4)
                os.replace(tmp, out)
            # Not worth it if the thumbnail isn't smaller than the original.
            if os.path.getsize(out) >= (img.size or os.path.getsize(src)):
                os.remove(out)
                return _skip(skip)
        except Exception:
            log.exception("Could not make a %dpx thumbnail of %s", width, img.filename)
            return _skip(skip)
    return out


# EXIF orientations that turn the picture a quarter turn, so its displayed width and height swap.
_QUARTER_TURNS = {5, 6, 7, 8}


def measure(path):
    """(width, height) of the image at path as it is displayed (after EXIF rotation), or None if it isn't
    a readable image. Reads only the header, so it is cheap even for big photos."""
    from PIL import Image as PILImage

    try:
        with PILImage.open(path) as im:
            w, h = im.size
            try:
                if im.getexif().get(0x0112) in _QUARTER_TURNS:
                    w, h = h, w
            except Exception:
                pass
            return (w, h) if w > 0 and h > 0 else None
    except Exception:
        return None


def _skip(marker):
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    open(marker, "w").close()
    return None


def make_all(img):
    for w in WIDTHS:
        make_thumb(img, w)


def remove_all(img):
    for w in WIDTHS:
        for path in (thumb_path(img.id, w), thumb_path(img.id, w) + ".skip"):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def backfill_sizes(limit=200):
    """Measure older images that have no stored size yet, then refresh the notes that embed them so they
    carry the sizes too (slow worker). Returns how many images were measured."""
    from .extensions import db
    from .models import Image, Note, utcnow
    from .notes import refresh_ocr_text

    imgs = (Image.query.filter(Image.mime_type.like("image/%"), Image.width.is_(None))
            .order_by(Image.created_at.desc()).limit(limit).all())
    if not imgs:
        return 0
    folder = current_app.config["UPLOAD_FOLDER"]
    for img in imgs:
        dims = measure(os.path.join(folder, img.filename))
        img.width, img.height = dims or (0, 0)  # 0 x 0: unreadable, don't try again
    db.session.flush()
    measured = [i.filename for i in imgs if i.width]
    if measured:
        notes = Note.query.filter(Note.encrypted.is_(None), Note.deleted_at.is_(None),
                                  db.or_(*[Note.content.contains(f, autoescape=True) for f in measured])).all()
        now = utcnow()
        for note in notes:
            refresh_ocr_text(note)
            note.synced_at = now  # so synced apps pick the sizes up; not an edit, updated_at stays
    db.session.commit()
    return len(imgs)


def backfill(limit=20):
    """Make missing thumbnails for older images, a few at a time (slow worker)."""
    from .models import Image
    done = 0
    q = Image.query.filter(Image.mime_type.like("image/%")).order_by(Image.created_at.desc())
    for img in q.yield_per(200):
        if done >= limit:
            break
        paths = [thumb_path(img.id, w) for w in WIDTHS]
        if all(os.path.exists(p) or os.path.exists(p + ".skip") for p in paths):
            continue
        make_all(img)
        done += 1
    return done
