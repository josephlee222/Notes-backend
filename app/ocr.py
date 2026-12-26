import logging
import os

from flask import current_app

from .extensions import db
from .models import Image, Note, utcnow

log = logging.getLogger(__name__)
MAX_OCR_CHARS = 20000


def extract_text(path):
    import pytesseract
    from PIL import ImageOps

    from .thumbs import open_picture, shrink_or_refuse

    with open_picture(path) as im:
        shrink_or_refuse(im, "L", (2500, 2500))
        im = ImageOps.exif_transpose(im)
        im.thumbnail((2500, 2500))
        im = im.convert("L")
        text = pytesseract.image_to_string(im, lang=current_app.config["OCR_LANG"], timeout=60)
    return " ".join(text.split())[:MAX_OCR_CHARS]


def process_pending_ocr(limit=5):
    from .notes import refresh_ocr_text

    imgs = Image.query.filter_by(ocr_status="pending").order_by(Image.created_at).limit(limit).all()
    for img in imgs:
        path = os.path.join(current_app.config["UPLOAD_FOLDER"], img.filename)
        try:
            img.ocr_text = extract_text(path) or None
            img.ocr_status = "done"
        except Exception as e:  # noqa: BLE001
            log.warning("OCR failed for %s: %s", img.filename, e)
            img.ocr_status = "failed"
        db.session.flush()
        now = utcnow()
        for note in Note.query.filter(Note.content.like(f"%{img.filename}%")).all():
            before = note.ocr_text
            refresh_ocr_text(note)
            if note.ocr_text != before:
                note.synced_at = now
        db.session.commit()
    return len(imgs)
