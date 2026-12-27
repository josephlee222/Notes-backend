"""Full-text search index (app/search_index.py): same results as the LIKE scan, kept current, self-repairing."""
from app.extensions import db
from app.search_index import as_written, ensure_search_index


def _titles(client, h, q):
    r = client.get("/api/notes", query_string={"q": q}, headers=h)
    assert r.status_code == 200
    return sorted(n["title"] for n in r.get_json()["notes"])


def _make(client, h):
    notes = [("Garden plan", "Tomatoes and basil", ["Home"]), ("Sprint review", "Ship the GARDEN app", ["Work"]),
             ("Quote test", 'He said "hi" (50% off)', []), ("Tiny", "a b c", ["Ideas/Big"]),
             ("Locked", "", [])]
    for title, content, tags in notes:
        assert client.post("/api/notes", json={"title": title, "content": content, "tags": tags},
                           headers=h).status_code == 201
    client.post("/api/notes", json={"title": "", "content": "", "encrypted": '{"garden":1}'}, headers=h)


QUERIES = ["garden", "GARD", "arden", "garden basil", "basil review", "\"hi\"", "50%", "(50", "ideas/b", "a",
           "b c", "zzz", "Work", "ship gar"]


def test_index_matches_like_scan(app, client, user_h):
    _make(client, user_h)
    without = {q: _titles(client, user_h, q) for q in QUERIES}
    with app.app_context():
        assert ensure_search_index() == "created"
        assert ensure_search_index() == "ok"
    withidx = {q: _titles(client, user_h, q) for q in QUERIES}
    assert withidx == without
    assert without["garden"] == ["Garden plan", "Sprint review"]
    assert without["arden"] == ["Garden plan", "Sprint review"]
    assert without["50%"] == ["Quote test"]


WRITTEN = {  # what the editor makes of a text, and what people look for when they read it
    "Is 3\\*4 twelve?": ["3*4", "3\\*4", "*4"], "a\\_b\\_ and a_b": ["a_b_", "a_b", "b_"], "It costs \\$5, not US\\$50": ["$5", "US$5", "us$"],
    "\\[x] done": ["[x]", "[x", "x]"], "12\\. December": ["12.", "2."], "R\\&D at 5\\<6": ["R&D", "5<6", "5<"], "a\\*b\\*c\\*d\\*e\\*f\\*g": ["b*c*d*e*f*g"],
}


def test_finds_what_people_read(app, client, user_h):
    """The editor writes 3\\*4 for 3*4: both find the note, with the index and without."""
    for i, content in enumerate(WRITTEN):
        client.post("/api/notes", json={"title": f"Note {i}", "content": content}, headers=user_h)
    client.post("/api/notes", json={"title": "Other", "content": "3 4 ab 50 x R D 5 6"}, headers=user_h)
    for indexed in (False, True):
        if indexed:
            with app.app_context():
                ensure_search_index()
        for i, terms in enumerate(WRITTEN.values()):
            for q in terms:
                assert _titles(client, user_h, q) == [f"Note {i}"], (q, indexed)
    assert list(as_written("garden")) == ["garden"] and len(list(as_written("*" * 200))) == 2
    assert len(list(as_written("a_b_c_d_e_f"))) == 32


def test_finds_both_widths_of_letters_and_digits(app, client, user_h):
    """午前９時 finds 午前9時 and the other way round, with the index and without; other words still don't."""
    notes = {"Narrow": "午前9時にABC会議室", "Wide": "午後９時にＡＢＣ会館", "カタログ": "x"}
    for title, content in notes.items():
        client.post("/api/notes", json={"title": title, "content": content}, headers=user_h)
    found = {"午前９時": ["Narrow"], "午後9時": ["Wide"], "９時": ["Narrow", "Wide"], "9時": ["Narrow", "Wide"], "ａｂｃ会": ["Narrow", "Wide"],
             "abc会": ["Narrow", "Wide"], "ｶﾀﾛｸﾞ": ["カタログ"], "ﾛｸﾞ": ["カタログ"], "8時": [], "午前８時": []}
    for indexed in (False, True):
        if indexed:
            with app.app_context():
                ensure_search_index()
        for q, titles in found.items():
            assert sorted(_titles(client, user_h, q)) == sorted(titles), (q, indexed)


def test_index_follows_edits_and_repairs_itself(app, client, user_h):
    with app.app_context():
        ensure_search_index()
    nid = client.post("/api/notes", json={"title": "Alpha", "content": "first words"}, headers=user_h).get_json()["id"]
    assert _titles(client, user_h, "first") == ["Alpha"]
    client.put(f"/api/notes/{nid}", json={"title": "Alpha", "content": "second words"}, headers=user_h)
    assert _titles(client, user_h, "first") == [] and _titles(client, user_h, "second") == ["Alpha"]
    client.put(f"/api/notes/{nid}", json={"tags": ["Travel"]}, headers=user_h)
    assert _titles(client, user_h, "travel") == ["Alpha"]
    client.delete(f"/api/notes/{nid}?permanent=true", headers=user_h)
    assert _titles(client, user_h, "second") == []

    # A batch migration recreates the notes table: triggers vanish and rowids change. ensure() repairs it.
    client.post("/api/notes", json={"title": "Beta", "content": "kept text"}, headers=user_h)
    with app.app_context():
        with db.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.exec_driver_sql("CREATE TABLE notes_copy AS SELECT * FROM notes ORDER BY title DESC")
            conn.exec_driver_sql("DROP TABLE notes")
            conn.exec_driver_sql("ALTER TABLE notes_copy RENAME TO notes")
        assert ensure_search_index() == "rebuilt"
    assert _titles(client, user_h, "kept") == ["Beta"]
    nid = client.post("/api/notes", json={"title": "Gamma", "content": "new after repair"}, headers=user_h)
    assert _titles(client, user_h, "after repair") == ["Gamma"]


def test_mcp_search_uses_index(app, client, user_h):
    from app.models import User
    from app.services import notes as svc
    _make(client, user_h)
    with app.app_context():
        ensure_search_index()
        alice = User.query.filter_by(username="alice").first()
        found, total = svc.search(alice, text="garden")
        assert total == 2 and sorted(n.title for n in found) == ["Garden plan", "Sprint review"]
