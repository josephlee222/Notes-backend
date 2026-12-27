"""Reading pictures in several languages (app/ocr.py), without Tesseract itself."""
import io
import os

import pytest
from PIL import Image as Picture

from app import ocr
from app.extensions import db
from app.models import Image, Note

READ = {"eng": (30, "PY TYE Receipt 1500"), "jpn+eng": (92, "京都 駅 前 店 Receipt 2026 年 12 月 1500 円"),
        "chi_sim": (70, "京都 职 前 店 Receipt 1500"), "chi_tra": (71, "京都 賤 前 店")}


@pytest.fixture
def tesseract(monkeypatch):
    """read[lang] = (confidence, text); a language that isn't in it isn't installed. calls: the languages asked for."""
    read, calls = {}, []

    def image_to_data(im, lang, timeout, output_type):
        calls.append(lang)
        if isinstance(read[lang], Exception):
            raise read[lang]
        sure, text = read[lang]
        words = text.split()
        return {"text": ["", *words], "conf": [-1, *[sure] * len(words)]}

    monkeypatch.setattr("pytesseract.image_to_data", image_to_data)
    monkeypatch.setattr("pytesseract.get_languages", lambda: {part for lang in read for part in lang.split("+")} | {"osd"})
    ocr._installed.cache_clear()
    yield read, calls
    ocr._installed.cache_clear()


def _png():
    buf = io.BytesIO()
    Picture.new("RGB", (30, 30), "white").save(buf, "PNG")
    buf.seek(0)
    return buf


def _upload(client, h):
    return client.post("/api/uploads", headers=h, data={"file": (_png(), "photo.png")},
                       content_type="multipart/form-data").get_json()


def _note(client, h, up):
    return client.post("/api/notes", headers=h, json={"title": "Photo", "content": f"![p]({up['url']})"}).get_json()


def _read(app, tmp_path):
    path = os.path.join(tmp_path, "p.png")
    Picture.new("RGB", (30, 30), "white").save(path)
    with app.app_context():
        return ocr.extract_text(path)


def test_english_is_read_once(app, tmp_path, tesseract):
    read, calls = tesseract
    read.update(READ, eng=(95, "TOTAL  $42.00\nCoffee Shop"))
    assert _read(app, tmp_path) == "TOTAL $42.00 Coffee Shop" and calls == ["eng"]


def test_the_most_confident_reading_wins(app, tmp_path, tesseract):
    read, calls = tesseract
    read.update(READ)
    assert _read(app, tmp_path) == "京都駅前店 Receipt 2026年12月1500円"  # no spaces inside, those beside Latin words stay
    assert calls == ["eng", "jpn+eng", "chi_sim", "chi_tra"]
    read["chi_tra"] = (93, "謝謝 光臨 Blue Lantern 咖啡")
    assert _read(app, tmp_path) == "謝謝光臨 Blue Lantern 咖啡"


def test_latin_text_stays_with_the_first_language(app, tmp_path, tesseract):
    read, _ = tesseract
    read.update(READ, eng=(85, "Crêperie du Port"))
    read.update({"jpn+eng": (91, "Creperie du Port"), "chi_sim": (89, "Creperie du Port"), "chi_tra": (90, "Creperie")})
    assert _read(app, tmp_path) == "Crêperie du Port"


def test_languages_that_are_missing_or_too_slow_are_left_out(app, tmp_path, tesseract):
    read, calls = tesseract
    read.update({"eng": READ["eng"]})
    app.config["OCR_LANG"] = "eng+deu"
    assert _read(app, tmp_path) == READ["eng"][1] and calls == ["eng"]
    read.update(READ, **{"jpn+eng": RuntimeError("Tesseract process timeout")})
    ocr._installed.cache_clear()
    assert _read(app, tmp_path) == "京都賤前店"


def test_a_picture_without_text_is_read_once(app, tmp_path, tesseract):
    read, calls = tesseract
    read.update(READ, eng=(0, ""))
    assert _read(app, tmp_path) == "" and calls == ["eng"]


@pytest.mark.parametrize("ink, behind", [("black", 255), ("white", 0), ("#1a237e", 255)])
def test_what_is_written_on_nothing_can_be_told_from_it(app, tmp_path, monkeypatch, ink, behind):
    seen, path = [], os.path.join(tmp_path, "p.png")
    monkeypatch.setattr(ocr, "_best_reading", lambda im: seen.append((im.getpixel((2, 2)), im.getpixel((20, 20)))) or "")
    im = Picture.new("RGBA", (40, 40), (0, 0, 0, 0))
    im.paste(ink, (10, 10, 30, 30))
    im.save(path)
    ocr.extract_text(path)
    im.quantize(8).save(path)  # a palette with one colour that is nothing
    ocr.extract_text(path)
    assert [nothing for nothing, _ in seen] == [behind] * 2
    assert all(abs(nothing - written) > 128 for nothing, written in seen)


def test_search_finds_chinese_and_japanese(app, client, user_h, tesseract):
    tesseract[0].update(READ)
    n = _note(client, user_h, _upload(client, user_h))
    with app.app_context():
        assert ocr.process_pending_ocr() == 1
    for q in ("京都駅前", "12月", "receipt"):
        assert [x["id"] for x in client.get(f"/api/notes?q={q}", headers=user_h).get_json()["notes"]] == [n["id"]], q


def test_old_pictures_are_read_again(app, client, user_h, tesseract):
    read, _ = tesseract
    read.update(READ, eng=(95, "RABIRMIO"))
    ups = [_upload(client, user_h) for _ in range(4)]
    notes = [_note(client, user_h, up) for up in ups[:3]]  # (the last one is in no note)
    runner = app.test_cli_runner()
    with app.app_context():
        assert ocr.process_pending_ocr() == 4
    out = runner.invoke(args=["read-pictures"]).output
    assert out.startswith("3 pictures in notes can be read again, 0 are waiting") and "--write" in out
    with app.app_context():
        assert Image.query.filter_by(ocr_status="pending").count() == 0
    assert runner.invoke(args=["read-pictures", "--write"]).output.startswith("3 pictures wait")

    def text(note):
        return client.get(f"/api/notes/{note['id']}", headers=user_h).get_json()["ocr_text"]

    # While they wait, notes keep the text they have, also when they are edited.
    client.put(f"/api/notes/{notes[0]['id']}", headers=user_h, json={"content": notes[0]["content"] + "\nmore"})
    assert text(notes[0]) == "RABIRMIO"
    # Newest first; a reading that fails or finds nothing doesn't take the old text away.
    read.update(READ)
    with app.app_context():
        assert ocr.process_pending_ocr(limit=1) == 1
    assert "京都駅前店" in text(notes[2]) and text(notes[0]) == text(notes[1]) == "RABIRMIO"
    read["eng"] = (0, "")
    with app.app_context():
        assert ocr.process_pending_ocr(limit=1) == 1
    read["eng"] = RuntimeError("Tesseract process timeout")
    with app.app_context():
        assert ocr.process_pending_ocr(limit=1) == 1 and ocr.process_pending_ocr() == 0
        assert {i.ocr_status for i in Image.query} == {"done"}
    assert text(notes[0]) == text(notes[1]) == "RABIRMIO"


def test_a_locked_notes_picture_is_not_read_again(app, client, user_h, tesseract):
    tesseract[0].update(READ)
    up = _upload(client, user_h)
    n = _note(client, user_h, up)
    with app.app_context():
        ocr.process_pending_ocr()
        note = db.session.get(Note, n["id"])
        note.encrypted, note.content = "{}", ""
        db.session.commit()
        assert ocr.read_again() == 0
