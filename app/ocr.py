"""Reads the text in uploaded pictures with Tesseract, so that search finds them (slow worker).

A picture is first read as OCR_LANG. English comes out of that with a confidence of 90 and more, Japanese and Chinese with
less than 80, whatever the letters it is mistaken for. So an unsure result is read once more in each of the East Asian
languages, and the reading Tesseract is most confident about is kept. Its own script detection isn't used: it took more
than every third Japanese or Chinese test picture for Latin or gave no answer.
"""
import logging
import os
import re
from functools import lru_cache

from flask import current_app

from .extensions import db
from .models import Image, Note, utcnow
from .services.plain import _WIDE
from .thumbs import MIME_TYPES

log = logging.getLogger(__name__)
MAX_OCR_CHARS = 20000
SURE = 90
# Each as it reads best: Japanese with English beside it, for the Latin words in it; Chinese alone, because it reads Latin
# words well itself, and Simplified and Traditional together mix the two up.
EAST_ASIAN = ("jpn+eng", "chi_sim", "chi_tra")
# Tesseract writes a space between all "words" it finds, also in 2026 年 12 月. (Those beside Latin words stay.)
SPACES = re.compile(rf"(?<={_WIDE.pattern}) (?={_WIDE.pattern}|\d)|(?<=\d) (?={_WIDE.pattern})")


@lru_cache
def _installed():
    import pytesseract

    return set(pytesseract.get_languages())


def _available(lang):
    """lang (one or several, a+b) without the languages that aren't installed."""
    return "+".join(part for part in lang.split("+") if part in _installed())


def _read(im, lang):
    """(how confident Tesseract is, 0 to 100, the text it read)."""
    import pytesseract

    found = pytesseract.image_to_data(im, lang=lang, timeout=60, output_type=pytesseract.Output.DICT)
    words = [(word, float(sure)) for word, sure in zip(found["text"], found["conf"]) if word.strip()]
    letters = sum(len(word) for word, _ in words)
    sure = sum(len(word) * sure for word, sure in words) / letters if letters else 0
    return sure, SPACES.sub("", " ".join(" ".join(word for word, _ in words).split()))


def _best_reading(im):
    first = _available(current_app.config["OCR_LANG"])
    sure, text = _read(im, first)
    if not text or sure >= SURE:  # nothing is found in a language when nothing is in another
        return text
    for lang in filter(None, map(_available, EAST_ASIAN)):
        if lang in (first, "eng"):
            continue
        try:
            more, other = _read(im, lang)
        except RuntimeError as e:  # it took too long
            log.warning("Reading a picture as %s: %s", lang, e)
            continue
        if more > sure and _WIDE.search(other):
            sure, text = more, other
    return text


def extract_text(path):
    from PIL import Image as Picture
    from PIL import ImageFilter, ImageOps, ImageStat

    from .thumbs import open_picture, shrink_or_refuse

    # One core for each picture: with four, Tesseract is hardly any faster on its own, and many times slower when
    # something else is busy.
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    with open_picture(path) as im:
        shrink_or_refuse(im, "L", (2500, 2500))
        im = ImageOps.exif_transpose(im)
        im.thumbnail((2500, 2500))
        if im.has_transparency_data:
            # Black ink on nothing would be black on black, so what is behind it is the opposite of the ink.
            im = im.convert("RGBA")
            ink = ImageStat.Stat(im.convert("L"), im.getchannel("A"))
            behind = "white" if ink.count[0] and ink.mean[0] < 128 else "black"
            im = Picture.alpha_composite(Picture.new("RGBA", im.size, behind), im)
        # The grain of a photo and the hard edges of a screenshot both read worse than slightly soft letters.
        im = im.convert("L").filter(ImageFilter.GaussianBlur(0.8))
        return _best_reading(im)[:MAX_OCR_CHARS]


def process_pending_ocr(limit=5):
    """Newest first: a picture someone has just added doesn't wait for old ones that are read again."""
    from .notes import refresh_ocr_text

    imgs = Image.query.filter_by(ocr_status="pending").order_by(Image.created_at.desc()).limit(limit).all()
    for img in imgs:
        path = os.path.join(current_app.config["UPLOAD_FOLDER"], img.filename)
        try:
            # (A picture read before keeps its text when nothing is found this time.)
            img.ocr_text = extract_text(path) or img.ocr_text
            img.ocr_status = "done"
        except Exception as e:  # noqa: BLE001
            log.warning("OCR failed for %s: %s", img.filename, e)
            img.ocr_status = "done" if img.ocr_text else "failed"
        db.session.flush()
        now = utcnow()
        for note in Note.query.filter(Note.content.like(f"%{img.filename}%")).all():
            before = note.ocr_text
            refresh_ocr_text(note)
            if note.ocr_text != before:
                note.synced_at = now
        db.session.commit()
    return len(imgs)


def read_again(write=False):
    """The pictures notes use wait to be read once more (`flask read-pictures`), at the slow worker's pace. Until then,
    and when nothing better is found, they keep the text they have. Returns how many."""
    from .notes import UPLOAD_REF

    used = set()
    for (content,) in (db.session.query(Note.content).filter(Note.encrypted.is_(None), Note.content.contains("/uploads/"))
                       .yield_per(100)):
        used.update(UPLOAD_REF.findall(content))
    ids = [i.id for i in db.session.query(Image.id, Image.filename).filter(
        Image.mime_type.in_(MIME_TYPES), Image.ocr_status != "pending") if i.filename in used]
    for some in [ids[i:i + 200] for i in range(0, len(ids), 200)] if write else []:
        Image.query.filter(Image.id.in_(some)).update({"ocr_status": "pending"})
        db.session.commit()
    return len(ids)
