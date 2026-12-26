"""Fast list building (app/note_rows.py) must return exactly what Note.to_dict() does."""
import pytest

from app.extensions import db
from app.models import Note, User, prefetch_notes
from app.note_rows import note_dicts


def _register(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    assert r.status_code == 201
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


def test_note_dicts_match_to_dict(app, client, user_h):
    bob = _register(client, "bob")
    assert client.put("/api/auth/me", json={"display_name": "Bobby"}, headers=bob).status_code == 200
    ids = []
    for i, extra in enumerate([{}, {"tags": ["Work", "Work/Projects"], "pinned": True, "color": "amber"},
                               {"reminder_at": "2030-01-02T03:04:05Z", "archived": True},
                               {"encrypted": '{"iv":"x"}', "title": "", "content": ""},
                               {"deleted": True}, {"is_template": True, "locked": True}]):
        r = client.post("/api/notes", json={"title": f"n{i}", "content": f"body {i}", **extra}, headers=user_h)
        assert r.status_code == 201
        ids.append(r.get_json()["id"])
    # One note shared to alice by bob (edit), one with a comment.
    shared = client.post("/api/notes", json={"title": "from bob", "content": "hi"}, headers=bob).get_json()["id"]
    assert client.post(f"/api/notes/{shared}/collaborators", json={"username": "alice", "permission": "edit"},
                       headers=bob).status_code in (200, 201)
    assert client.post(f"/api/notes/{shared}/comments", json={"body": "nice"}, headers=user_h).status_code == 201

    with app.app_context():
        alice = User.query.filter_by(username="alice").first()
        from app.notes import _accessible_query
        q = _accessible_query(alice).order_by(Note.pinned.desc(), Note.updated_at.desc())
        slow = [n.to_dict(viewer=alice) for n in prefetch_notes(q.all(), alice)]
        fast = note_dicts(q, alice)
        assert fast == slow and len(fast) == 7
        assert {d["permission"] for d in fast} == {"owner", "edit"}
        assert [d["owner_name"] for d in fast if d["id"] == shared] == ["Bobby"]
        assert [d["comment_count"] for d in fast if d["id"] == shared] == [1]
        # Without a viewer every note reads as "owner".
        assert {d["permission"] for d in note_dicts(q, None)} == {"owner"}
        db.session.rollback()

    # The endpoints that use it still answer the same shapes.
    full = client.get("/api/notes?include_deleted=true", headers=user_h).get_json()
    assert len(full["notes"]) == 7 and full["server_time"].endswith("Z")
    trash = client.get("/api/trash", headers=user_h).get_json()
    assert [n["title"] for n in trash["notes"]] == ["n4"] and trash["notes"][0]["purge_at"].endswith("Z")
    cal = client.get("/api/calendar?from=2029-12-01T00:00:00Z&to=2030-02-01T00:00:00Z", headers=user_h).get_json()
    assert [n["title"] for n in cal["reminders"]] == ["n2"]


def test_json_provider_keeps_flask_formats(app):
    import uuid
    from dataclasses import dataclass
    from datetime import datetime

    from flask.json.provider import DefaultJSONProvider
    from markupsafe import Markup

    from app.models import iso

    @dataclass
    class Point:
        x: int

    with app.test_request_context():
        plain = DefaultJSONProvider(app)
        for value in ({"b": 1, "a": [None, True, False]}, "日本語 é 🎉 \u2028 \x00 \" \\ </script>", [1.0, 0.1, 1e22, -0.0],
                      iso(datetime(2026, 1, 2, 3, 4, 5, 600)), uuid.UUID(int=5), Markup("<b>"), Point(1), {1: "x"}, (1, 2),
                      "half an emoji \ud83d", {"\ud83d": ["\udc00"]}):
            assert app.json.loads(app.json.dumps(value)) == plain.loads(plain.dumps(value))
        assert app.json.dumps({"b": "é", "a": None}) == '{"b":"é","a":null}'  # in the order given, not escaped
        assert app.json.response({"t": "x\ud83d"}).get_data() == b'{"t": "x\\ud83d"}'
        # Routes send dates as text (models.iso). One that slips through comes out as ISO 8601 as well.
        assert app.json.dumps({"d": datetime(2026, 1, 2, 3, 4, 5)}) == '{"d":"2026-01-02T03:04:05"}'
        assert app.json.dumps(float("nan")) == "null"  # NaN isn't JSON
        with pytest.raises(TypeError):
            app.json.dumps(object())
        assert app.json.loads('{"big": 123456789012345678901234567890}')["big"] == 123456789012345678901234567890
        assert app.json.response({"a": 1}).get_data() == b'{"a":1}'
        assert app.json.dumps({"big": 2 ** 70}) == '{"big":1180591620717411303424}'


def test_large_json_is_gzipped(client, user_h):
    import gzip
    import json
    for i in range(20):
        client.post("/api/notes", json={"title": f"n{i}", "content": "words " * 100}, headers=user_h)
    plain = client.get("/api/notes", headers=user_h)
    assert "Content-Encoding" not in plain.headers
    r = client.get("/api/notes", headers={**user_h, "Accept-Encoding": "gzip, br"})
    assert r.headers["Content-Encoding"] == "gzip" and "Accept-Encoding" in r.headers["Vary"]
    assert json.loads(gzip.decompress(r.data))["notes"] == plain.get_json()["notes"]
    small = client.get("/api/config", headers={"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in small.headers


def test_server_timing_header(client, user_h):
    r = client.get("/api/notes", headers=user_h)
    assert r.headers["Server-Timing"].startswith("app;dur=")
