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
# Decoding takes 3 to 4 bytes of memory for each pixel, whatever the file's size: a flat 13000 x 13000 PNG of under
# 1 MB would take 2 GB on its way to a thumbnail. Pictures with more pixels than this are left as they are.
MAX_PIXELS = 50_000_000
# The formats Pillow opens by reading only the start of the file. Some others decode the whole picture at once (ICO).
FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "AVIF", "BMP", "TIFF")
MIME_TYPES = {f"image/{f.lower()}" for f in FORMATS}  # how uploads of them are stored
_decoding = threading.BoundedSemaphore(2)  # pictures decoded at the same time in each process
_locks = {}
_locks_guard = threading.Lock()


def thumb_dir():
    return os.path.join(current_app.config["UPLOAD_FOLDER"], "thumbs")


def thumb_name(image_id, width):
    return f"{image_id}-{width}.webp"


def thumb_path(image_id, width):
    return os.path.join(thumb_dir(), thumb_name(image_id, width))


def open_picture(file):
    """A picture of any size, opened but not decoded. Raises an error for anything else."""
    from PIL import Image as PILImage

    return PILImage.open(file, formats=FORMATS)


def shrink_or_refuse(im, mode, size):
    """Prepare an opened, not yet decoded picture for being scaled down to size. JPEGs are decoded at 1/2, 1/4 or 1/8
    of their size, never below what is asked for; only progressive ones are taken into memory whole all the same.
    ValueError if there are still too many pixels to decode."""
    whole = im.size
    im.draft(mode, size)
    width, height = whole if im.info.get("progressive") else im.size
    if width * height > MAX_PIXELS:
        raise ValueError(f"{width} x {height} pixels is too large to decode")


def _lock(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def make_thumb(img, width):
    """Create (if needed) the WebP thumbnail of img at width. Returns its path, or None to serve the
    original instead: not an image, animated, already small, or unreadable."""
    if width not in WIDTHS:
        return None
    _render(img, (width,))
    out = thumb_path(img.id, width)
    return out if os.path.exists(out) else None


def make_all(img):
    """Make every thumbnail of img that is missing, decoding the original only once."""
    _render(img, WIDTHS)


def _render(img, widths):
    from PIL import Image as PILImage
    from PIL import ImageOps

    if img.mime_type not in MIME_TYPES:
        return
    todo = sorted((w for w in widths if not _done(img.id, w)), reverse=True)
    if not todo:
        return
    src = os.path.join(current_app.config["UPLOAD_FOLDER"], img.filename)
    if not os.path.exists(src):
        return
    locks = [_lock(thumb_path(img.id, w)) for w in todo]  # widest first, in the same order everywhere
    for lk in locks:
        lk.acquire()
    try:
        todo = [w for w in todo if not _done(img.id, w)]  # another thread may have made them meanwhile
        if not todo:
            return
        original = img.size or os.path.getsize(src)
        try:
            with _decoding, open_picture(src) as im:
                # (The other pictures in an MPO aren't frames: it shows its first one.)
                if im.format != "MPO" and getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                    for w in todo:
                        _skip(w, img)  # keep animations as they are
                    return
                # Displayed width, before any reduced-scale decode (which can land exactly on a thumbnail
                # width and must not count as "already small").
                full_w = im.height if _quarter_turn(im) else im.width
                # Several times faster than decoding a whole phone photo and then throwing most of it away.
                shrink_or_refuse(im, "RGB", (todo[0], todo[0]))
                im = ImageOps.exif_transpose(im)
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() or "transparency" in im.info else "RGB")
                for w in todo:  # widest first: each smaller size is made from the one before
                    if full_w <= w:
                        _skip(w, img)  # already small enough: no upscaling, the original is fine
                        continue
                    if im.width != w:
                        im = im.resize((w, max(1, round(im.height * w / im.width))), PILImage.LANCZOS)
                    out = thumb_path(img.id, w)
                    os.makedirs(thumb_dir(), exist_ok=True)
                    tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"
                    im.save(tmp, "WEBP", quality=QUALITY, method=4)
                    # Not worth it if the thumbnail isn't smaller than the original.
                    if os.path.getsize(tmp) >= original:
                        os.remove(tmp)
                        _skip(w, img)
                    else:
                        os.replace(tmp, out)
        except Exception as e:
            log.warning("No thumbnails of %s: %s", img.filename, e, exc_info=not isinstance(e, ValueError))
            for w in todo:
                if not _done(img.id, w):
                    _skip(w, img)
    finally:
        for lk in reversed(locks):
            lk.release()


def _quarter_turn(im):
    if "exif" not in im.info and im.width * im.height > MAX_PIXELS:
        return False  # Pillow would decode a whole PNG to look for one at its end
    try:
        return im.getexif().get(0x0112) in _QUARTER_TURNS
    except Exception:
        return False


def _done(image_id, width):
    out = thumb_path(image_id, width)
    # A .skip marker remembers "serve the original", so it isn't retried on every request.
    return os.path.exists(out) or os.path.exists(out + ".skip")


# EXIF orientations that turn the picture a quarter turn, so its displayed width and height swap.
_QUARTER_TURNS = {5, 6, 7, 8}


def measure(path):
    """(width, height) of the image at path as it is displayed (after EXIF rotation), or None if it isn't
    a readable image. Reads only the header, so it is cheap even for big photos; only a PNG has to be decoded to look
    for a rotation at its end."""
    try:
        with _decoding, open_picture(path) as im:
            w, h = im.size
            if _quarter_turn(im):
                w, h = h, w
            return (w, h) if w > 0 and h > 0 else None
    except Exception:
        return None


def _skip(width, img):
    marker = thumb_path(img.id, width) + ".skip"
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    open(marker, "w").close()


_pool = None
_pool_guard = threading.Lock()


def make_all_later(img):
    """Make img's thumbnails on a background thread, so the upload request can answer straight away.
    Until they exist, ?w= requests make them on demand (waiting for this thread if it is busy on them)."""
    global _pool
    app = current_app._get_current_object()
    if not app.config.get("THUMBS_IN_BACKGROUND", True):
        make_all(img)
        return None
    with _pool_guard:
        if _pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="thumbs")
    return _pool.submit(_make_all_by_id, app, img.id)


def _make_all_by_id(app, image_id):
    from .extensions import db
    from .models import Image
    with app.app_context():
        try:
            img = db.session.get(Image, image_id)
            if img is not None:
                make_all(img)
        except Exception:
            log.exception("Background thumbnails failed for %s", image_id)
        finally:
            db.session.remove()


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
    q = Image.query.filter(Image.mime_type.in_(MIME_TYPES)).order_by(Image.created_at.desc())
    for img in q.yield_per(200):
        if done >= limit:
            break
        if all(_done(img.id, w) for w in WIDTHS):
            continue
        make_all(img)
        done += 1
    return done
