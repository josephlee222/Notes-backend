"""Custom modules: installing packages (app/modules/custom) and serving them on their own origin (ext_host.py)."""
import io
import json
import os
import shutil
import stat
import struct
import threading
import zipfile

import pytest

from app import create_app
from app.cli import ensure_admin
from app.extensions import db

from .conftest import login

EXT = "https://notes-ext.example.test"
HOST = {"Host": "notes-ext.example.test"}


@pytest.fixture
def app(tmp_path):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/test.db",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "MODULES_DIR": str(tmp_path / "modules"),
        "MODULES_EXT_ORIGIN": EXT,
        "PUBLIC_URL": "https://notes-api.example.test",
        "FRONTEND_URL": "https://notes.example.test",
        "CORS_ORIGINS": ["https://notes.example.test"],
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "adminpass",
        "ALLOW_REGISTRATION": True,
    })
    with app.app_context():
        db.create_all()
        ensure_admin()
    yield app


def manifest(**kw):
    m = {"id": "kanban", "name": "Kanban", "version": "1.0.0", "hostApi": 1, "summary": "Boards from checklists",
         "permissions": ["notes.read", "ui"], "slots": [{"type": "page", "title": "Board"},
                                                        {"type": "codeblock", "language": "kanban"}],
         "network": []}
    m.update(kw)
    return m


def package(m=None, files=None, folder="", raw=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(folder + "module.json", raw if raw is not None else json.dumps(m or manifest()))
        for path, body in (files if files is not None else {"index.html": "<h1>Board</h1>",
                                                            "app.js": "console.log(1)"}).items():
            z.writestr(folder + path, body)
    return buf.getvalue()


def install(client, h, data, **fields):
    return client.post("/api/admin/modules/packages", headers=h,
                       data={"file": (io.BytesIO(data), "m.zip"), **fields}, content_type="multipart/form-data")


def me_module(client, h, mid):
    return next((m for m in client.get("/api/auth/me", headers=h).get_json()["modules"]
                 if m["id"] == mid), None)


def base_of(client, h, mid="kanban"):
    """The module's address, without the origin."""
    return me_module(client, h, mid)["custom"]["base"].removeprefix(EXT)


def test_install_switch_and_remove(client, admin_h, user_h, app):
    r = install(client, admin_h, package())
    assert r.status_code == 201, r.get_json()
    entry = next(m for m in r.get_json()["modules"] if m["id"] == "kanban")
    assert entry["policy"] == "off" and entry["custom"]["installed_by"] == "admin"
    assert entry["custom"]["base"].startswith(f"{EXT}/kanban/1.0.0/") and entry["custom"]["files"] == 2

    # Off until the admin picks a policy; then people choose.
    mine = me_module(client, user_h, "kanban")
    assert mine["enabled"] is False and mine["reason"] == "admin_off"
    assert mine["custom"]["permissions"] == ["notes.read"] and mine["custom"]["entry"] == "index.html"
    assert client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "available"}).status_code == 200
    assert me_module(client, user_h, "kanban")["enabled"] is False
    assert client.put("/api/modules/kanban", headers=user_h, json={"enabled": True}).status_code == 200
    assert me_module(client, user_h, "kanban")["enabled"] is True
    with app.app_context():
        from app.models import User
        from app.modules import enabled_by_id
        assert enabled_by_id(User.query.filter_by(username="alice").one().id, "kanban") is True

    # Remove: files, policy and choices go.
    assert client.delete("/api/admin/modules/packages/kanban", headers=admin_h).status_code == 200
    assert me_module(client, user_h, "kanban") is None
    assert not os.path.exists(os.path.join(app.config["MODULES_DIR"], "kanban"))
    assert client.put("/api/modules/kanban", headers=user_h, json={"enabled": True}).status_code == 404
    assert client.delete("/api/admin/modules/packages/kanban", headers=admin_h).status_code == 404
    with app.app_context():
        from app.models import ModulePolicy, UserModule
        assert ModulePolicy.query.filter_by(module_id="kanban").count() == 0
        assert UserModule.query.filter_by(module_id="kanban").count() == 0


def test_what_a_module_may_ask_for_later_reaches_the_apps(client, admin_h, user_h):
    install(client, admin_h, package(manifest(permissions=["gallery"], optionalPermissions=["storage", "labels.read", "storage"])))
    got = me_module(client, user_h, "kanban")["custom"]
    assert (got["permissions"], got["optional"]) == (["gallery"], ["labels.read", "storage"])
    install(client, admin_h, package(manifest(version="1.0.1", optionalPermissions=[])))
    assert me_module(client, user_h, "kanban")["custom"]["optional"] == []


def test_only_admins_install(client, user_h):
    assert install(client, user_h, package()).status_code == 403


def test_updates_keep_one_version_to_undo(client, admin_h, app):
    assert install(client, admin_h, package()).status_code == 201
    assert install(client, admin_h, package()).status_code == 409  # same version again
    assert install(client, admin_h, package(manifest(version="1.1.0"))).status_code == 201
    r = install(client, admin_h, package(manifest(version="1.2.0")))
    entry = next(m for m in r.get_json()["modules"] if m["id"] == "kanban")
    assert entry["custom"]["version"] == "1.2.0" and entry["custom"]["can_undo"] is True
    root = os.path.join(app.config["MODULES_DIR"], "kanban")
    assert sorted(os.listdir(root)) == ["1.1.0", "1.2.0"]
    r = client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h)
    entry = next(m for m in r.get_json() if m["id"] == "kanban")
    assert entry["custom"]["version"] == "1.1.0" and entry["custom"]["can_undo"] is False
    assert sorted(os.listdir(root)) == ["1.1.0"]
    assert client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h).status_code == 409


def test_missing_files_come_back_with_the_same_zip(client, admin_h, user_h, app):
    """After restoring a backup from before modules were in them: the module is known, its folder is gone."""
    old, new = package(), package(manifest(version="1.1.0"))
    for data in (old, new):
        assert install(client, admin_h, data).status_code == 201
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "always_on"})
    assert client.post("/api/modules/kanban/consent", headers=user_h, json={"allow": True}).status_code == 200
    shutil.rmtree(app.config["MODULES_DIR"])

    def admins():
        return next(m for m in client.get("/api/admin/modules", headers=admin_h).get_json() if m["id"] == "kanban")

    m = admins()
    assert m["custom"]["files_missing"] is True and m["custom"]["can_undo"] is False
    mine = me_module(client, user_h, "kanban")
    assert mine["enabled"] and "base" not in mine["custom"]  # the apps say it can't be opened
    r = client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h)
    assert r.status_code == 409 and "missing" in r.get_json()["error"]

    assert install(client, admin_h, new).status_code == 201
    m = admins()
    assert m["custom"]["files_missing"] is False and m["custom"]["version"] == "1.1.0" and m["policy"] == "always_on"
    assert client.get("/kanban/1.1.0/index.html", headers=HOST).status_code == 200
    mine = me_module(client, user_h, "kanban")
    assert mine["custom"]["base"] and mine["custom"]["granted"] == ["notes.read"]
    assert install(client, admin_h, new).status_code == 409  # nothing missing: an installed version stays as it is

    assert install(client, admin_h, old).status_code == 201  # the version to go back to, too
    m = admins()
    assert m["custom"]["version"] == "1.1.0" and m["custom"]["can_undo"] is True


def test_zipped_folder_is_accepted(client, admin_h):
    assert install(client, admin_h, package(folder="kanban-1.0.0/")).status_code == 201


def _broken_zip(password=False, method=None, checksum=False):
    """A zip with something changed in the headers of every file, or in what the first one holds."""
    data = bytearray(package())
    for mark, flags, how, crc in ((b"PK\x03\x04", 6, 8, 14), (b"PK\x01\x02", 8, 10, 16)):
        at = data.find(mark)
        while at >= 0:
            if password:
                data[at + flags] |= 1
            if method:
                struct.pack_into("<H", data, at + how, method)
            if checksum:
                struct.pack_into("<I", data, at + crc, 1)
            at = data.find(mark, at + 4)
    return bytes(data)


def _symlink_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("module.json", json.dumps(manifest()))
        z.writestr("index.html", "x")
        info = zipfile.ZipInfo("link.js")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, "/etc/passwd")
    return buf.getvalue()


@pytest.mark.parametrize("data, needle", [
    (b"not a zip", "isn't a zip"),
    (package(files={"index.html": "x"}, raw="{"), "valid JSON"),
    (package(manifest(id="Kanban!")), "\"id\""),
    (package(manifest(id="graph")), "built-in"),
    (package(manifest(version="1.0")), "\"version\""),
    (package(manifest(hostApi=9)), "newer version of Notes"),
    (package(manifest(permissions=["notes.delete"])), "\"permissions\""),
    (package(manifest(optionalPermissions=["webhooks"])), "\"optionalPermissions\" may hold notes.read"),
    (package(manifest(optionalPermissions="storage")), "\"optionalPermissions\" may hold"),
    (package(manifest(optionalPermissions=["storage", "notes.read"])),
     "\"notes.read\" is in \"permissions\" and in \"optionalPermissions\""),
    (package(manifest(slots=[])), "\"slots\""),
    (package(manifest(slots=[{"type": "codeblock", "language": "mermaid"}])), "codeblock"),
    (package(manifest(slots=[{"type": "page"}, {"type": "page"}])), "listed twice"),
    (package(manifest(slots=[{"type": "codeblock", "language": "kanban"},
                             {"type": "codeblock", "language": "kanban", "title": "Again"}])), "listed twice"),
    (package(manifest(slots=[{"type": "codeblock", "language": "kanban", "template": "```\nx"}])), "template"),
    (package(manifest(slots=[{"type": "codeblock", "language": "kanban", "template": "x" * 2001}])), "template"),
    (package(manifest(slots=[{"type": "panel"}])), "\"title\""),
    (package(manifest(slots=[{"type": "note_action"}])), "\"title\""),
    (package(manifest(network=["http://api.example.com"])), "https origin"),
    (package(manifest(network=["https://api.example.com/path"])), "https origin"),
    (package(manifest(entry="main.html")), "\"entry\""),
    (package(manifest(icon="../icon.svg")), "\"icon\""),
    (package(files={"index.html": "x", "../evil.js": "x"}), "isn't allowed"),
    (package(files={"index.html": "x", "server.php": "x"}), "can't be in a package"),
    (_symlink_zip(), "link"),
    (package(manifest(id="kanban\n")), "\"id\""),
    (package(manifest(version="1.0.0\n")), "\"version\""),
    (package(manifest(slots=[{"type": "codeblock", "language": "kanban\n"}])), "\"language\""),
    (package(manifest(network=["https://api.example.com\n"])), "https origin"),
    (package(manifest(network=["https://api.example.com:0"])), "https origin"),
    (package(manifest(network=["https://api.example.com:65536"])), "https origin"),
    (package(manifest(network=["https://api.example.com.:443"])), "https origin"),
    (_broken_zip(password=True), "has a password"),
    (_broken_zip(method=99), "damaged"),
    (_broken_zip(checksum=True), "damaged"),
    (package()[:200], "isn't a zip"),
    (package(files={"index.html": "x", "a.js": "1", "a.js/b.js": "2"}), "both a file and a folder"),
    (package(files={"index.html": "x", "A.js/b.js": "1", "a.js": "2"}), "both a file and a folder"),
    (package(files={"index.html": "x", "é" * 120 + ".js": "1"}), "isn't allowed"),  # too long for the disk
    (package(raw="[" * 100_000), "nested too deeply"),
    (package(raw='{"id": ' + "9" * 5000 + "}"), "valid JSON"),
    (package(manifest(name="\ud83d")), "valid JSON"),  # half an emoji
    (package(manifest(name_localized=["カンバン"])), "\"name_localized\" must hold a text for each language"),
    (package(manifest(name_localized={"Japanese": "カンバン"})), "\"name_localized\" must hold a text for each language"),
    (package(manifest(name_localized={"ja\n": "カンバン"})), "\"name_localized\" must hold a text for each language"),
    (package(manifest(name_localized={f"a{chr(97 + i % 26)}{chr(97 + i // 26)}": "x" for i in range(31)})), "up to 30"),
    (package(manifest(name_localized={"ja": " "})), "\"ja\" in \"name_localized\" must be text of 1 to 60"),
    (package(manifest(summary_localized={"zh-Hant": "x" * 201})), "\"zh-Hant\" in \"summary_localized\" must be"),
    (package(manifest(summary=None, summary_localized={"ja": "x"})), "needs a \"summary\" too"),
    (package(manifest(slots=[{"type": "page", "title_localized": {"ja": "x"}}])), "needs a \"title\" too"),
    (package(manifest(slots=[{"type": "panel", "title": "Board", "title_localized": {"ja": 1}}])), "\"title_localized\""),
    (package(manifest(slots=[{"type": "codeblock", "language": "kanban", "template": "- a",
                              "template_localized": {"ja": "```"}}])), "\"ja\" in \"template_localized\" must be"),
    (package(manifest(slots=[{"type": "codeblock", "language": f"k{i}", "template": "x",
                              "template_localized": {t: "x" * 2000 for t in ("ja", "de", "fr")}} for i in range(20)])),
     "over 100 KB"),
])
def test_bad_packages_are_refused(client, admin_h, data, needle):
    r = install(client, admin_h, data)
    assert r.status_code in (400, 422), r.get_json()
    assert needle in r.get_json()["error"]


def test_unzipped_size_limit(client, admin_h, app):
    app.config["MODULE_MAX_UNZIPPED_MB"] = 0.01
    r = install(client, admin_h, package(files={"index.html": "x" * 20000}))
    assert r.status_code == 422 and "unpacks to more than" in r.get_json()["error"]


def test_files_are_served_on_the_module_origin(client, admin_h, user_h):
    assert install(client, admin_h, package(manifest(network=["https://api.example.com"]), files={"index.html": "<h1>Board</h1>", "js/app.js": "1",
                                                   "data.json": "{}"})).status_code == 201
    base = base_of(client, user_h)
    r = client.get(base, headers=HOST)
    assert r.status_code == 200 and r.data == b"<h1>Board</h1>"
    assert r.headers["Content-Type"].startswith("text/html")
    csp = r.headers["Content-Security-Policy"]
    assert f"script-src {EXT}/kanban/1.0.0/ 'wasm-unsafe-eval';" in csp and "'unsafe-eval'" not in csp
    assert f"worker-src {EXT}/kanban/1.0.0/ blob:;" in csp
    assert f"connect-src {EXT}/kanban/1.0.0/ https://api.example.com;" in csp
    assert "frame-ancestors https://notes.example.test" in csp and "default-src 'none'" in csp
    # Pictures: its own, ones uploaded to Notes and from the hosts it declares, not from any website.
    assert (f"img-src {EXT}/kanban/1.0.0/ data: blob: https://notes-api.example.test/uploads/ "
            "https://api.example.com;") in csp
    assert "webrtc 'block'" in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff" and "Set-Cookie" not in r.headers
    assert r.headers["Cache-Control"] == "private, max-age=300, no-transform"  # no Cloudflare Rocket Loader or beacon
    js = client.get(base + "js/app.js", headers=HOST)
    assert js.status_code == 200 and js.headers["Content-Type"].startswith("text/javascript")
    assert "immutable" in js.headers["Cache-Control"]
    for path in ("/kanban/1.0.0/module.json", base + "module.json", base + "/module.json", base + "./module.json",
                 "/kanban/1.0.0//module.json", "/kanban/1.0.0/../../test.db",
                 base + "../../../test.db", "/kanban/1.0.0/%2e%2e/x.js", "/kanban/1.0.0%0a/index.html",
                 "/kanban/2.0.0/index.html", "/other/1.0.0/index.html", "/", "/kanban/1.0.0/missing.js"):
        assert client.get(path, headers=HOST).status_code == 404, path
    assert client.post("/kanban/1.0.0/", headers=HOST).status_code == 405
    # The API itself isn't reachable on the module origin, and module files aren't served on the API's host.
    assert client.get("/api/auth/me", headers=HOST).status_code == 404
    assert client.get("/kanban/1.0.0/index.html").status_code == 404
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    assert client.get("/kanban/1.0.0/", headers=HOST).status_code == 404


def test_a_repaired_package_has_its_own_address(client, admin_h, user_h, app):
    """The same version again, after an undo, a removal or in place of itself: nobody goes on with the old files."""
    def pack(version, text):
        return package(manifest(version=version), files={"index.html": text, "app.js": text})

    def installed(data, **fields):
        r = install(client, admin_h, data, **fields)
        assert r.status_code == 201, r.get_json()
        return base_of(client, user_h)

    def served(address):
        r = client.get(address, headers=HOST)
        return r.data.decode(), r.headers["Cache-Control"]

    forever, never = "public, max-age=31536000, immutable", "no-store"
    installed(pack("1.0.0", "one"))
    first = pack("1.1.0", "broken")
    broken = installed(first)
    assert served(broken + "app.js") == ("broken", forever)
    client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h)
    fixed = installed(pack("1.1.0", "fixed"))
    assert fixed != broken and served(fixed + "app.js") == ("fixed", forever)
    # Pages that are still open ask at the address they know. They get what is there now, and nobody keeps that.
    assert served(broken + "app.js") == ("fixed", never)
    assert served("/kanban/1.1.0/app.js") == ("fixed", never)
    assert served("/kanban/1.1.0/") == ("fixed", "no-store, no-transform")
    better = installed(pack("1.1.0", "better"), sure="1")
    assert better not in (fixed, broken) and served(better + "app.js") == ("better", forever)
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    assert installed(first) == broken  # the same package is at the same address, on any server
    assert served(broken + "app.js") == ("broken", forever)


def test_a_file_asked_for_while_its_package_goes(client, admin_h, user_h, app, monkeypatch):
    from app.modules.custom import ext_host
    look = ext_host.installed

    def then(change):
        def installed(folder):
            monkeypatch.setattr(ext_host, "installed", look)
            found = look(folder)
            assert change().status_code < 300
            return found
        monkeypatch.setattr(ext_host, "installed", installed)

    def served():
        r = client.get(base + "app.js", headers=HOST)
        return r.status_code, r.data.decode(), r.headers["Cache-Control"]

    install(client, admin_h, package(files={"index.html": "", "app.js": "old"}))
    base = base_of(client, user_h)
    then(lambda: install(app.test_client(), admin_h, package(files={"index.html": "", "app.js": "new"}), sure="1"))
    assert served() == (200, "new", "no-store")  # a browser would have kept it for good as the old one's

    base = base_of(client, user_h)
    monkeypatch.setattr(ext_host, "open", lambda *a: open(os.path.join(app.config["MODULES_DIR"], "gone")), raising=False)
    assert served() == (404, "Not found\n", "no-store")


def test_modules_installed_before_addresses_had_a_stamp(client, admin_h, user_h, app):
    """Their folders say nothing about the package: they stay at the address they had, so open pages and browsers go on."""
    assert install(client, admin_h, package()).status_code == 201
    about = os.path.join(app.config["MODULES_DIR"], "kanban", "1.0.0", "module.json")
    with open(about, encoding="utf-8") as f:
        kept = json.load(f)
    del kept["sha256"]
    with open(about, "w", encoding="utf-8") as f:
        json.dump(kept, f)
    assert kept == manifest(permissions=["notes.read"], entry="index.html", slots=me_module(client, user_h, "kanban")["custom"]["slots"])
    assert base_of(client, user_h) == "/kanban/1.0.0/"
    assert "immutable" in client.get("/kanban/1.0.0/app.js", headers=HOST).headers["Cache-Control"]
    # Until something else takes the place.
    r = install(client, admin_h, package(files={"index.html": "x", "app.js": "2"}), sure="1")
    assert r.status_code == 201 and base_of(client, user_h) != "/kanban/1.0.0/"
    assert client.get("/kanban/1.0.0/app.js", headers=HOST).headers["Cache-Control"] == "no-store"


def test_asks_before_it_installs_something_unexpected(client, admin_h, user_h, app):
    def ask(data, **fields):
        r = install(client, admin_h, data, **fields)
        assert r.status_code == 409, r.get_json()
        assert "modules" not in r.get_json() and r.get_json().pop("error")
        return {k: v for k, v in r.get_json().items() if k != "error"}

    def state():
        m = next(m for m in client.get("/api/admin/modules", headers=admin_h).get_json() if m["id"] == "kanban")
        return m["custom"]["version"], m["custom"]["can_undo"]

    cards = package(manifest(id="cards", name="Flashcards"))
    assert install(client, admin_h, package(manifest(version="1.9.0"))).status_code == 201
    assert ask(cards, **{"for": "kanban"}) == {"code": "other_module", "name": "Flashcards", "version": "1.0.0",
                                              "installed": None}
    assert me_module(client, user_h, "cards") is None
    assert install(client, admin_h, cards, **{"for": "kanban", "sure": "1"}).status_code == 201
    runs = {"version": "1.9.0", "name": "Kanban", "permissions": ["notes.read"]}
    assert ask(package(manifest(version="1.9.0", name="Board"))) == {
        "code": "same_version", "name": "Board", "version": "1.9.0", "installed": "1.9.0", "id": "kanban", "runs": runs}
    # A newer one needs no question (1.10.0 comes after 1.9.0, and 2.0.0-beta.2 before 2.0.0).
    assert install(client, admin_h, package(manifest(version="1.10.0")), **{"for": "kanban"}).status_code == 201
    assert state() == ("1.10.0", True)

    # What people chose, agreed to and saved stays, and so does the version before.
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "always_on"})
    client.post("/api/modules/kanban/consent", headers=user_h, json={"allow": True, "permissions": ["notes.read"]})
    again = package(manifest(version="1.10.0"), files={"index.html": "again"})
    assert install(client, admin_h, again, sure="1").status_code == 201
    assert state() == ("1.10.0", True) and me_module(client, user_h, "kanban")["custom"]["granted"] == ["notes.read"]
    assert client.get(base_of(client, user_h), headers=HOST).data == b"again"

    # Back to an older one on purpose, which can be undone too.
    old = package(manifest(version="1.9.0"), files={"index.html": "old"})
    assert ask(old, **{"for": "kanban"}) == {
        "code": "older", "name": "Kanban", "version": "1.9.0", "installed": "1.10.0", "id": "kanban",
        "runs": {**runs, "version": "1.10.0"}}
    assert install(client, admin_h, old, **{"for": "kanban", "sure": "1"}).status_code == 201
    assert state() == ("1.9.0", True) and client.get(base_of(client, user_h), headers=HOST).data == b"old"
    client.post("/api/admin/modules/packages/kanban/undo", headers=admin_h)
    assert state() == ("1.10.0", False) and client.get(base_of(client, user_h), headers=HOST).data == b"again"
    assert ask(package(manifest(version="1.10.0-beta.2")))["code"] == "older"


def test_versions_in_order():
    from app.modules.custom import _order
    order = ["0.9.9", "1.0.0-1", "1.0.0-2", "1.0.0-10", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-beta", "1.0.0", "1.9.0",
             "1.10.0"]
    assert sorted(reversed(order), key=_order) == order


def test_a_failed_install_changes_nothing(client, admin_h, user_h, app, monkeypatch):
    from app.modules import custom
    assert install(client, admin_h, package()).status_code == 201
    base = base_of(client, user_h)

    def fail(*a):
        raise RuntimeError("the disk is full")
    app.testing = app.config["PROPAGATE_EXCEPTIONS"] = False
    monkeypatch.setattr(custom.webhooks, "sync_hook", fail)
    for version in ("1.0.0", "2.0.0"):
        r = install(client, admin_h, package(manifest(version=version), files={"index.html": "new"}), sure="1")
        assert r.status_code == 500
    assert base_of(client, user_h) == base and client.get(base, headers=HOST).data == b"<h1>Board</h1>"
    assert os.listdir(os.path.join(app.config["MODULES_DIR"], "kanban")) == ["1.0.0"]


def test_two_installs_at_once(client, admin_h, user_h, app):
    """A double click, or two admins: one gets in, the other is asked."""
    data, codes = package(), []
    threads = [threading.Thread(target=lambda: codes.append(install(app.test_client(), admin_h, data).status_code))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [201, 409, 409, 409]
    assert client.get(base_of(client, user_h), headers=HOST).status_code == 200


def test_another_admin_removes_it_at_the_same_time(client, admin_h, app, monkeypatch):
    """Between saving and answering, or while the list is read: the answer is right, and nobody gets a 500."""
    import app.modules as modules
    from app.modules import custom

    listed = modules.admin_summary

    def removed_first():
        assert custom.remove("kanban")
        return listed()
    monkeypatch.setattr(modules, "admin_summary", removed_first)
    r = install(client, admin_h, package())
    assert r.status_code == 201 and r.get_json()["installed"] == {"id": "kanban", "version": "1.0.0"}
    monkeypatch.undo()

    assert install(client, admin_h, package()).status_code == 201
    packages = custom.active_packages
    answers = [lambda: packages(), dict]  # there for the first look, gone for the second
    monkeypatch.setattr(custom, "active_packages", lambda: (answers.pop(0) if answers else dict)())
    r = client.get("/api/admin/modules", headers=admin_h)
    assert r.status_code == 200 and "kanban" not in [m["id"] for m in r.get_json()]


def test_note_slots_reach_the_apps(client, admin_h, user_h):
    """Code blocks, side panels and note menu actions: what the apps need to show them comes with the modules list."""
    slots = [{"type": "codeblock", "language": "kanban", "title": "Kanban board", "template": "To do\n- First card\n"},
             {"type": "codeblock", "language": "lanes"},
             {"type": "panel", "title": "Board", "entry": "panel.html"},
             {"type": "note_action", "title": "Add to board", "entry": "action.html"}]
    files = {"index.html": "x", "panel.html": "x", "action.html": "x"}
    assert install(client, admin_h, package(manifest(slots=slots), files)).status_code == 201
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    got = me_module(client, user_h, "kanban")["custom"]["slots"]
    assert got == [
        {"type": "codeblock", "entry": "index.html", "language": "kanban", "title": "Kanban board",
         "template": "To do\n- First card"},
        {"type": "codeblock", "entry": "index.html", "language": "lanes", "title": "Kanban block"},
        {"type": "panel", "entry": "panel.html", "title": "Board"},
        {"type": "note_action", "entry": "action.html", "title": "Add to board"},
    ]


def test_texts_in_other_languages_reach_the_apps(client, admin_h, user_h):
    """Names, summaries and the titles and starting texts of slots may come in several languages (name_localized...)."""
    ja = {"ja": " カンバン ", "zh-Hant": "看板", "pt-BR": "Quadro"}
    slots = [{"type": "page"},
             {"type": "codeblock", "language": "kanban", "title": "Kanban board", "title_localized": {"ja": "カンバンボード"},
              "template": "To do", "template_localized": {"ja": "\n未着手\n- カード\n"}},
             {"type": "panel", "title": "Board", "title_localized": {}}]
    kanban = manifest(name_localized=ja, summary_localized={"ja": "ボード"}, slots=slots)
    assert install(client, admin_h, package(kanban)).status_code == 201
    got = me_module(client, user_h, "kanban")["custom"]
    assert got["name"] == "Kanban" and got["name_localized"] == {"ja": "カンバン", "zh-Hant": "看板", "pt-BR": "Quadro"}
    assert got["summary_localized"] == {"ja": "ボード"}
    assert got["slots"] == [
        {"type": "page", "entry": "index.html", "title": "Kanban"},
        {"type": "codeblock", "entry": "index.html", "language": "kanban", "title": "Kanban board",
         "title_localized": {"ja": "カンバンボード"}, "template": "To do", "template_localized": {"ja": "未着手\n- カード"}},
        {"type": "panel", "entry": "index.html", "title": "Board"},
    ]
    listed = next(m for m in client.get("/api/admin/modules", headers=admin_h).get_json() if m["id"] == "kanban")
    assert listed["name"] == "Kanban" and listed["custom"]["name_localized"]["ja"] == "カンバン"
    # A question about the zip can be asked in the admin's language too.
    asked = install(client, admin_h, package(kanban))
    assert asked.status_code == 409 and asked.get_json()["name_localized"]["ja"] == "カンバン"
