"""The clean-up of what the web app's old editor wrote into notes (app/services/clean_text.py, clean_notes.py)."""
import base64
import json
import time
from datetime import timedelta
from pathlib import Path

import pytest
from pycrdt import Text

from app.extensions import db
from app.models import Note, NoteLiveClient, NoteVersion, User, utcnow
from app.search_index import ensure_search_index
from app.services import clean_notes
from app.services.clean_text import clean, codes_in
from tests.test_live import Ed

CASES = json.loads(Path(__file__).with_name("clean_cases.json").read_text("utf-8"))
OLD, NEW = "**Agenda:&#x20;**&#x62;udget for the trip", "**Agenda:** budget for the trip"


def test_what_the_old_editor_wrote():
    """The web app's tests hold the same file against its reader: both texts of a case are the same note."""
    wrong = [(before, after, clean(before)) for before, after in CASES if clean(before) != after]
    assert not wrong and len(CASES) > 200


def test_a_second_time_changes_nothing():
    assert all(clean(after) == after for _, after in CASES)


@pytest.mark.parametrize("before, after", [
    (OLD, NEW),
    ("u&#x6E;_&#x62;elie&#x76;_&#x61;ble", "un*believ*able"),
    ("**重要：**&#x5FC5;ず読む", "**重要：**必ず読む"),
    ("- **Agenda:&#x20;**&#xA;budget", "- **Agenda:**\n  budget"),
    ("**Pay rent&#x20;**&#x1F4C5; 2026-01-02", "**Pay rent** 📅 2026-01-02"),
    ("one&#x20;\n&#x20;\ntwo &#x20;", "one\n\\\ntwo"),
    ("abc\n\\", "abc"), ("- abc\n  \\\n- d", "- abc\n- d"), ("a\n\n\\\n\nb", "a\n\n\n\nb"), ("a\n\n&#x20;\n\nb", "a\n\n\n\nb"),
    ("| **a&#x20;** | b&#x20; |\n| - | - |\n| \\| | _c&#x20;_ |", "| **a** | b |\n| - | - |\n| \\| | _c_ |"),
    ("a&#x20;\r\nb\r\n", "a\r\nb\r\n"),
    # A list the old editor wrote again in a note from Windows: only its lines end in \n.
    ("Trip\r\n\r\n- **Pack:&#x20;**&#x74;ent\n- stove\n- map\r\n\r\nBye\r\n", "Trip\r\n\r\n- **Pack:** tent\n- stove\n- map\r\n\r\nBye\r\n"),
    ("**A:&#x20;**&#xA;b\r\nc\n", "**A:**\r\nb\r\nc\n"), ("_&nbsp;_&#x62; x&#x20;", "_&nbsp;_&#x62; x"),
    ("**A:&#x20;**&#xA;- x", "**A:** &#xA;- x"), ("http\\://e.co&#x6D;_a_", "http\\://e.com*a*"),
    ("[**plan&#x20;**](https://e.com/a&#x20;b)&#x20;", "[**plan** ](https://e.com/a&#x20;b)"),
])
def test_codes_go(before, after):
    assert clean(before) == after


@pytest.mark.parametrize("text", [
    "```\nx&#x20;\n**a&#x20;**\n```", "    **code&#x20;**&#x62;", "- a\n\n      code&#x20;", "~~~\n```\nx&#x20;", "`**a&#x20;**&#x62;`",
    "$x&#x20;$ and $$y&#x20;$$", "$$\ny&#x20;\n$$", "<div>\nx&#x20;\n</div>", "<!-- a\n\nx&#x20;\n\n-->", "[1]: https://e.com/&#x20;",
    "---\ntitle: x&#x20;\n---", "![**p&#x20;**&#x62;](https://e.com/a.png)",
    "In HTML, &#x41; is an A and \\&#x20; a space", "**&#x41;**", "**bold** &#x62;ut", "&#x5fc5; &#24517; &nbsp;",  # typed by people
    "**Note:**&#x74;ext", "~~!~~&#x74;",  # nothing else would read the same
    "&#x20;- no list", "&#x20;# no heading", "&#x20;  indented",
    "- [ ] &#x20;", "> &#x20;", "- a\n\n&#x20;\n\n- another list", "x&#xD83D;**y**",
    "one\n\\\ntwo", "ends in \\\\", "", "a&#x20;\rb&#x20;", "a\n\\\n<b>c</b>", "-&#xA;", "- > a\n> b\n\n    code&#x20;", "<![CDATA[\n\nb&#x20;\n]]>",
])
def test_anything_else_stays(text):
    assert clean(text) == text


def test_no_letter_is_ever_lost(monkeypatch):
    """Whatever goes wrong in the clean-up: the note stays as it was."""
    from app.services import clean_text
    monkeypatch.setattr(clean_text, "_once", lambda content, _effort: content.replace("milk", ""))
    assert clean("Buy milk&#x20;") == "Buy milk&#x20;"


def test_odd_text_is_quick():
    n = 100_000
    start = time.process_time()
    for part in ("**a:&#x20;**&#x62;c ", "**Note:**&#x74;ext **a:&#x20;**&#x62;", "&#x20;", "**&#x20;", "_&#x61;", "&#x61;_b_", "> ", "- ", "\\\n",
                 "[&#x20;", "| &#x20;", "`&#x20;"):
        clean((part * n)[:n] + "&#x20;")
    assert time.process_time() - start < 60  # (10 s here)


def test_many_odd_lines_share_the_effort(monkeypatch):
    """One line may take a few seconds when its codes have to be tried one by one, but not each of a thousand."""
    from app.services import clean_text
    read_again, same = [], clean_text._same
    monkeypatch.setattr(clean_text, "_EFFORT", 20_000)
    monkeypatch.setattr(clean_text, "_same", lambda old, new: read_again.append(len(old)) or same(old, new))
    odd = "_&#xA;" * 40
    text = clean("\n\n".join([odd] * 100 + ["**Note:&#x20;**&#x74;ext"]))
    assert text.endswith("**Note:** text")  # what can go at once still goes
    assert sum(read_again) < 20_000 + 5 * len(odd) * 101  # (at least two tries for each line, each time through)


# ---- all stored notes ----------------------------------------------------------

def _note(client, h, content, **fields):
    r = client.post("/api/notes", headers=h, json={"title": "Plan", "content": content, **fields})
    assert r.status_code == 201
    return r.get_json()


def _get(client, h, note):
    return client.get(f"/api/notes/{note['id']}", headers=h).get_json()


@pytest.fixture
def a_while_ago(app, monkeypatch):
    """Notes made in a test are old enough to be cleaned."""
    monkeypatch.setattr(clean_notes, "IN_USE", timedelta(0))
    monkeypatch.setattr(clean_notes, "PAUSE", 0)


def _clean(client, h, apply):
    r = client.post("/api/admin/clean-text", headers=h, json={"apply": apply})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_all_notes(app, client, user_h, admin_h, a_while_ago):
    with app.app_context():
        ensure_search_index()
    note = _note(client, user_h, f"{OLD}\nBye&#x20;")
    trashed = _note(client, user_h, OLD, deleted=True)
    template = _note(client, user_h, OLD, is_template=True)
    plain = _note(client, user_h, "Nothing to do in &#x41;")
    locked = _note(client, user_h, "", encrypted='{"v":1,"data":"&#x20;"}')
    r = client.post("/api/marketplace", headers=user_h, json={"note_id": template["id"], "description": "", "category": "work"})
    assert r.status_code == 201, r.get_json()
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]

    counts = {"notes": 4, "codes": 9, "changed": 0, "more": False, "skipped": {"locked": 1, "in_use": 0, "erased": 0, "failed": 0}}
    assert _clean(client, admin_h, False) == counts and _get(client, user_h, note) == note
    assert _clean(client, admin_h, True) == {**counts, "changed": 4}

    now = _get(client, user_h, note)
    assert now["content"] == f"{NEW}\nBye"
    assert now["edited_at"] == note["edited_at"] and now["updated_at"] > note["updated_at"]
    assert _get(client, user_h, template)["content"] == NEW and _get(client, user_h, locked) == locked
    assert _get(client, user_h, plain) == plain
    listing = client.get("/api/marketplace", headers=user_h).get_json()["templates"][0]
    assert client.get(f"/api/marketplace/{listing['id']}", headers=user_h).get_json()["content"] == NEW
    # Other devices hear of it, History has the old text, and search the new one.
    changed = {n["id"] for n in client.get("/api/notes", query_string={"since": since}, headers=user_h).get_json()["notes"]}
    assert changed == {note["id"], trashed["id"], template["id"]}
    [version] = client.get(f"/api/notes/{note['id']}/versions", headers=user_h).get_json()["versions"]
    assert version["source"] == "Clean-up"
    r = client.get(f"/api/notes/{note['id']}/versions/{version['id']}", headers=user_h)
    assert r.get_json()["content"] == f"{OLD}\nBye&#x20;"
    found = client.get("/api/notes", query_string={"q": "budget"}, headers=user_h).get_json()["notes"]
    assert {n["id"] for n in found} >= {note["id"]}
    with app.app_context():
        assert ensure_search_index() == "ok"

    again = _clean(client, admin_h, True)
    assert again["notes"] == again["codes"] == again["changed"] == 0
    assert _get(client, user_h, note) == now


def test_notes_in_use_wait(app, client, user_h, admin_h, a_while_ago, monkeypatch):
    note, opened = _note(client, user_h, OLD), _note(client, user_h, OLD)
    monkeypatch.setattr(clean_notes, "IN_USE", timedelta(minutes=5))
    found = _clean(client, admin_h, True)
    assert found["skipped"]["in_use"] == found["notes"] == 2 and found["changed"] == 0
    with app.app_context():
        long_ago = utcnow() - timedelta(hours=1)
        db.session.query(Note).update({"updated_at": long_ago})
        db.session.add(NoteLiveClient(note_id=opened["id"], client_id="tab", user_id=User.query.filter_by(username="alice").one().id))
        db.session.commit()
    found = _clean(client, admin_h, True)
    assert (found["changed"], found["skipped"]["in_use"]) == (1, 1)
    assert _get(client, user_h, note)["content"] == NEW and _get(client, user_h, opened)["content"] == OLD


def test_a_note_changed_in_between_waits(app, client, user_h, a_while_ago):
    note = _note(client, user_h, OLD)
    with app.app_context():
        assert clean_notes._write(Note, {note["id"]: ("what it said before", "x")}) == 0
        assert db.session.get(Note, note["id"]).content == OLD and not NoteVersion.query.count()


def test_one_odd_note_does_not_stop_the_others(client, user_h, admin_h, a_while_ago, monkeypatch):
    odd, note = _note(client, user_h, "odd&#x20;"), _note(client, user_h, OLD)

    def failing(content):
        if content.startswith("odd"):
            raise IndexError
        return clean(content)

    monkeypatch.setattr(clean_notes, "clean", failing)
    found = _clean(client, admin_h, True)
    assert (found["changed"], found["skipped"]["failed"]) == (1, 1)
    assert _get(client, user_h, note)["content"] == NEW and _get(client, user_h, odd)["content"] == "odd&#x20;"


@pytest.mark.parametrize("typed", ["**Agenda:** budget for the whole trip", "**Agenda:&#x20;**&#x62;udget for the whole trip"])
def test_an_unsent_edit_of_the_same_paragraph(client, user_h, admin_h, a_while_ago, typed):
    """A device that was offline during the clean-up sends an edit made from the old text."""
    note = _note(client, user_h, f"{OLD}\n\nBye&#x20;")
    assert _clean(client, admin_h, True)["changed"] == 1
    r = client.put(f"/api/notes/{note['id']}", headers=user_h, json={
        "title": "Plan", "content": f"{typed}\n\nBye&#x20;", "updated_at": note["updated_at"], "base_title": "Plan",
        "base_content": note["content"]})
    assert r.status_code == 200 and r.get_json()["content"] == f"{typed}\n\nBye"


def test_a_live_editor_that_was_away(client, user_h, admin_h, a_while_ago):
    """Its typing took the same codes out of the live document: it joins a new one, or those words would be there twice."""
    note = _note(client, user_h, OLD)
    away, back = Ed(client, user_h, note["id"]), Ed(client, user_h, note["id"])
    away.poll()
    back.poll()
    at, end = len("**Agenda:"), OLD.index("udget")
    before = away.doc.get_state()
    away.type(at, "** b")
    del away.doc.get("content", type=Text)[at + 4:end + 4]
    away.pending = [base64.b64encode(away.doc.get_update(before)).decode()]
    assert away.text == NEW
    assert _clean(client, admin_h, True)["changed"] == 1
    back.poll()
    assert away.poll()["reset"]
    assert away.text == back.text == _get(client, user_h, note)["content"] == NEW


def test_no_webhook_or_push(app, client, user_h, admin_h, a_while_ago, monkeypatch):
    from app import note_events
    told = []
    monkeypatch.setattr(note_events, "_after", [told.extend])
    _note(client, user_h, OLD)
    assert len(told) == 1
    _clean(client, admin_h, True)
    assert len(told) == 1


def test_only_for_admins(client, user_h, admin_h):
    assert client.post("/api/admin/clean-text", headers=user_h, json={"apply": True}).status_code == 403
    assert client.post("/api/admin/clean-text", headers=admin_h, json={"apply": "yes"}).status_code == 400


def test_command(app, client, user_h, a_while_ago):
    note = _note(client, user_h, OLD)
    run = app.test_cli_runner().invoke
    out = run(args=["clean-text"]).output
    assert "2 codes in 1 notes" in out and "Changed: 0" in out and "Agenda" not in out and _get(client, user_h, note)["content"] == OLD
    assert "Changed: 1" in run(args=["clean-text", "--apply"]).output and _get(client, user_h, note)["content"] == NEW


def test_codes_in():
    assert codes_in("a&#x20;\n\\\n&#x41;") == 3 and codes_in(None) == 0
