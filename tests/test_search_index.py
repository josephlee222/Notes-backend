"""Full-text search index (app/search_index.py): same results as the LIKE scan, kept current, self-repairing."""
from app.extensions import db
from app.search_index import ensure_search_index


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
