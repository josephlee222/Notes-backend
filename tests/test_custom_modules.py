"""Custom modules: installing packages (app/modules/custom) and serving them on their own origin (ext_host.py)."""
import io
import json
import os
import shutil
import stat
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


def install(client, h, data):
    return client.post("/api/admin/modules/packages", headers=h,
                       data={"file": (io.BytesIO(data), "m.zip")}, content_type="multipart/form-data")


def me_module(client, h, mid):
    return next((m for m in client.get("/api/auth/me", headers=h).get_json()["modules"]
                 if m["id"] == mid), None)


def test_install_switch_and_remove(client, admin_h, user_h, app):
    r = install(client, admin_h, package())
    assert r.status_code == 201, r.get_json()
    entry = next(m for m in r.get_json()["modules"] if m["id"] == "kanban")
    assert entry["policy"] == "off" and entry["custom"]["installed_by"] == "admin"
    assert entry["custom"]["base"] == f"{EXT}/kanban/1.0.0/" and entry["custom"]["files"] == 2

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


def test_only_admins_install(client, user_h):
    assert install(client, user_h, package()).status_code == 403


def test_updates_keep_one_version_to_undo(client, admin_h, app):
    assert install(client, admin_h, package()).status_code == 201
    assert install(client, admin_h, package()).status_code == 422  # same version again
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
    assert install(client, admin_h, new).status_code == 422  # nothing missing: an installed version stays as it is

    assert install(client, admin_h, old).status_code == 201  # the version to go back to, too
    m = admins()
    assert m["custom"]["version"] == "1.1.0" and m["custom"]["can_undo"] is True


def test_zipped_folder_is_accepted(client, admin_h):
    assert install(client, admin_h, package(folder="kanban-1.0.0/")).status_code == 201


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
])
def test_bad_packages_are_refused(client, admin_h, data, needle):
    r = install(client, admin_h, data)
    assert r.status_code in (400, 422), r.get_json()
    assert needle in r.get_json()["error"]


def test_unzipped_size_limit(client, admin_h, app):
    app.config["MODULE_MAX_UNZIPPED_MB"] = 0.01
    r = install(client, admin_h, package(files={"index.html": "x" * 20000}))
    assert r.status_code == 422 and "unpacks to more than" in r.get_json()["error"]


def test_files_are_served_on_the_module_origin(client, admin_h):
    assert install(client, admin_h, package(manifest(network=["https://api.example.com"]), files={"index.html": "<h1>Board</h1>", "js/app.js": "1",
                                                   "data.json": "{}"})).status_code == 201
    r = client.get("/kanban/1.0.0/", headers=HOST)
    assert r.status_code == 200 and r.data == b"<h1>Board</h1>"
    assert r.headers["Content-Type"].startswith("text/html")
    csp = r.headers["Content-Security-Policy"]
    assert f"script-src {EXT}/kanban/1.0.0/;" in csp
    assert f"connect-src {EXT}/kanban/1.0.0/ https://api.example.com;" in csp
    assert "frame-ancestors https://notes.example.test" in csp and "default-src 'none'" in csp
    # Pictures: its own, ones uploaded to Notes and from the hosts it declares, not from any website.
    assert (f"img-src {EXT}/kanban/1.0.0/ data: blob: https://notes-api.example.test/uploads/ "
            "https://api.example.com;") in csp
    assert "webrtc 'block'" in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff" and "Set-Cookie" not in r.headers
    assert r.headers["Cache-Control"] == "private, max-age=300, no-transform"  # no Cloudflare Rocket Loader or beacon
    js = client.get("/kanban/1.0.0/js/app.js", headers=HOST)
    assert js.status_code == 200 and js.headers["Content-Type"].startswith("text/javascript")
    assert "immutable" in js.headers["Cache-Control"]
    for path in ("/kanban/1.0.0/module.json", "/kanban/1.0.0/../../test.db", "/kanban/1.0.0/%2e%2e/x.js",
                 "/kanban/2.0.0/index.html", "/other/1.0.0/index.html", "/", "/kanban/1.0.0/missing.js"):
        assert client.get(path, headers=HOST).status_code == 404, path
    assert client.post("/kanban/1.0.0/", headers=HOST).status_code == 405
    # The API itself isn't reachable on the module origin, and module files aren't served on the API's host.
    assert client.get("/api/auth/me", headers=HOST).status_code == 404
    assert client.get("/kanban/1.0.0/index.html").status_code == 404
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    assert client.get("/kanban/1.0.0/", headers=HOST).status_code == 404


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
