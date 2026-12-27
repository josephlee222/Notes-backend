"""An export holds what it takes to get the notes back, and an import takes it back as it was."""
import io
import zipfile

from .test_live import _reg

FIELDS = ("title", "content", "tags", "pinned", "archived", "color", "is_template", "created_at", "edited_at")


def put(client, h, **data):
    r = client.post("/api/notes", headers=h, json=data)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def notes_of(client, h):
    notes = client.get("/api/notes", headers=h).get_json()["notes"]
    return sorted(({k: n[k] for k in FIELDS} for n in notes), key=lambda n: (n["title"], n["content"]))


def export(client, h):
    return client.get("/api/export", headers=h).data


def send(client, h, data, name="e.zip"):
    r = client.post("/api/import", headers=h, data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")
    return r.get_json()


def one(client, h, text, name="x.md"):
    before = {n["id"] for n in client.get("/api/notes", headers=h).get_json()["notes"]}
    assert send(client, h, text.encode() if isinstance(text, str) else text, name) == {"imported": 1}
    return next(n for n in client.get("/api/notes", headers=h).get_json()["notes"] if n["id"] not in before)


def test_there_and_back(client, user_h):
    dates = {"created_at": "2026-01-02T03:04:05.678000Z", "edited_at": "2026-02-03T04:05:06.789000Z"}
    put(client, user_h, title="Plans", content="  two spaces first", color="green", tags=["Home/Garden", "2026"], pinned=True, **dates)
    put(client, user_h, title="Old", content="\n\nempty lines first", archived=True, **dates)
    put(client, user_h, title="Weekly", content="    code\n\n", is_template=True, **dates)
    put(client, user_h, title="", content="# A heading\n\nand no title", **dates)
    put(client, user_h, title="", content="", **dates)
    put(client, user_h, title="Its own settings", content="---\naliases: [x]\n---\n\ntext", **dates)
    put(client, user_h, title="A rule", content="---\n\nbelow it", **dates)
    put(client, user_h, title="x: 'y' " * 30, content="long title", **dates)
    put(client, user_h, title="plans", content="the other one", **dates)
    data = export(client, user_h)
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert len({n.lower() for n in names}) == len(names) == 10 and "left-out.txt" not in names
    bob_h = _reg(client, "bob")
    assert send(client, bob_h, data) == {"imported": 9}
    assert notes_of(client, bob_h) == notes_of(client, user_h)


def test_locked_notes_are_named_as_left_out(client, user_h):
    put(client, user_h, title="Open", content="x")
    n = put(client, user_h, title="", content="", locked=True, encrypted="scrambled")
    data = export(client, user_h)
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert [x for x in zf.namelist() if x.startswith("notes/")] == ["notes/Open.md"]
    assert n["id"] in zf.read("left-out.txt").decode()
    assert send(client, _reg(client, "bob"), data) == {"imported": 1}  # and that list is no note


def test_exports_from_before(client, user_h):
    old = ("---\nid: x\ntitle: ''\ntags: []\nfolder: {}\npinned: false\ncreated_at: '2026-01-02T03:04:05Z'\n"
           "updated_at: '2026-01-02T03:04:05Z'\n---\n\n  spaces first")
    n = one(client, user_h, old.format("null"))
    assert (n["title"], n["content"], n["tags"]) == ("", "  spaces first", [])
    assert one(client, user_h, old.format("Life"))["tags"] == ["Life"]


def test_exports_of_the_web_app(client, user_h):
    note = ('---\ntitle: "Harbour"\ntags: ["Sea"]\npinned: false\narchived: true\ncolor: "blue"\nlocked: true\n'
            'created_at: "2026-01-02T03:04:05Z"\nupdated_at: "2026-01-02T03:04:05Z"\naliases: [Port]\n---\n\n![a](files/a.png)')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in {"Harbour.md": note, "notes.json": "{}", "files/a.png": "x", "files/readme.txt": "y",
                           "__MACOSX/._Harbour.md": "\0"}.items():
            zf.writestr(name, text)
    assert send(client, user_h, buf.getvalue()) == {"imported": 1, "skipped": ["files/a.png", "files/readme.txt"],
                                                       "not_locked": ["Harbour"]}
    [n] = notes_of(client, user_h)
    assert n == {"title": "Harbour", "content": "---\naliases: [Port]\n---\n\n![a](files/a.png)", "tags": ["Sea"],
                 "pinned": False, "archived": True, "color": "blue", "is_template": False,
                 "created_at": "2026-01-02T03:04:05Z", "edited_at": "2026-01-02T03:04:05Z"}


def test_files_of_other_apps_keep_what_we_do_not_know(client, user_h):
    n = one(client, user_h, "---\ntitle: Boat\ntags: [a]\naliases:\n  - Dinghy\nmood: good\n---\n\n# Hull\n")
    assert (n["title"], n["tags"]) == ("Boat", ["a"])
    assert n["content"] == "---\naliases:\n  - Dinghy\nmood: good\n---\n\n# Hull\n"
    broken = "---\ntitle: [\n---\ntext"  # no YAML: nothing of it is dropped
    assert one(client, user_h, broken)["content"] == broken
    n = one(client, user_h, b"\xef\xbb\xbf---\r\ntitle: From Windows\r\n---\r\n\r\ntext")
    assert (n["title"], n["content"]) == ("From Windows", "text")
    assert one(client, user_h, "just text", "My file.txt")["title"] == "My file"


def test_a_file_over_the_limit(app, client, user_h, monkeypatch):
    monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 1024 * 1024)
    r = client.post("/api/import", headers=user_h, data={"file": (io.BytesIO(bytes(1024 * 1024 + 1)), "e.zip")},
                    content_type="multipart/form-data")
    assert r.status_code == 413 and "up to 1 MB" in r.get_json()["error"]
