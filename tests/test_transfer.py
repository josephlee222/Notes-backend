"""An export holds what it takes to get the notes back. (The web app reads it: src/backup/importExport.test.js there.)"""
import io
import zipfile

import yaml

FIELDS = ("title", "tags", "pinned", "archived", "color", "is_template", "created_at", "edited_at", "reminder_at")


def put(client, h, **data):
    r = client.post("/api/notes", headers=h, json=data)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def export(client, h):
    return zipfile.ZipFile(io.BytesIO(client.get("/api/export", headers=h).data))


def notes_in(zf):
    out = {}
    for name in zf.namelist():
        if name.startswith("notes/"):
            _, settings, text = zf.read(name).decode().split("---\n", 2)
            settings = yaml.safe_load(settings)
            out[settings["id"]] = {**{k: settings.get(k) for k in FIELDS}, "content": text}
    return out


def test_every_setting_and_space_is_in_it(client, user_h):
    dates = {"created_at": "2026-01-02T03:04:05.678000Z", "edited_at": "2026-02-03T04:05:06.789000Z"}
    for note in (
            {"title": "Plans", "content": "  two spaces first", "color": "green", "tags": ["Home/Garden", "2026"], "pinned": True},
            {"title": "Old", "content": "\n\nempty lines first", "archived": True, "reminder_at": "2099-01-01T00:00:00Z"},
            {"title": "Weekly", "content": "    code\n\n", "is_template": True},
            {"title": "", "content": "# A heading\n\nand no title"},
            {"title": "", "content": ""},
            {"title": "Its own settings", "content": "---\naliases: [x]\n---\n\ntext"},
            {"title": "A rule", "content": "---\n\nbelow it"},
            {"title": "x: 'y' " * 30, "content": "long title"},
            {"title": "plans", "content": "the other one"}):
        put(client, user_h, **note, **dates)
    zf = export(client, user_h)
    names = [n.lower() for n in zf.namelist()]
    assert len(set(names)) == len(names) == 10 and "notes.json" in names and "left-out.txt" not in names
    assert notes_in(zf) == {n["id"]: {k: n[k] for k in (*FIELDS, "content")}
                            for n in client.get("/api/notes", headers=user_h).get_json()["notes"]}


def test_locked_notes_are_named_as_left_out(client, user_h):
    put(client, user_h, title="Open", content="x")
    n = put(client, user_h, title="", content="", locked=True, encrypted="scrambled")
    zf = export(client, user_h)
    assert [x for x in zf.namelist() if x.startswith("notes/")] == ["notes/Open.md"]
    assert n["id"] in zf.read("left-out.txt").decode()
