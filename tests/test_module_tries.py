"""Trying a module without installing it (app/modules/custom/tries.py), and what ext_host.py says about its files."""
import io
import os
import threading
import time

from app.extensions import db
from app.models import AppSetting, utcnow
from app.modules.custom import rpc

from .test_custom_modules import EXT, HOST, app, install, manifest, me_module, package  # noqa: F401
from .test_module_asks import asked, decide, water
from .test_module_packages import _limits, maker  # noqa: F401


def start(client, h, data):
    return client.post("/api/admin/module-tries", headers=h, data={"file": (io.BytesIO(data), "x.zip")})


def tried(client, h, data):
    r = start(client, h, data)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["info"]


def page(client, info, path=""):
    return client.get(info["base"].removeprefix(EXT) + path, headers=HOST)


def folders(app):
    return os.path.join(app.config["MODULES_DIR"], "_try")


def test_opened_without_being_installed(client, admin_h, user_h, app):  # noqa: F811
    made = manifest(id="water", name_localized={"ja": "水"}, permissions=["notes.read"], optionalPermissions=["storage"],
                    network=["https://api.example.com"], entry="main.html")
    data = package(made, files={"main.html": "<h1>Water</h1>", "js/app.js": "1", "index.html": "x"})
    info = tried(client, admin_h, data)
    assert (info["id"], info["name"], info["version"], info["entry"]) == ("water", "Kanban", "1.0.0", "main.html")
    assert info["permissions"] == ["notes.read", "network:api.example.com"] and info["optional"] == ["storage"]
    assert info["network"] == ["https://api.example.com"] and info["slots"][0]["type"] == "page"
    assert info["base"].startswith(f"{EXT}/_try/") and len(info["base"]) == len(f"{EXT}/_try/") + 33
    assert me_module(client, admin_h, "water") is None

    r = page(client, info)
    own, csp = info["base"], r.headers["Content-Security-Policy"]
    assert r.status_code == 200 and r.data == b"<h1>Water</h1>"
    assert r.headers["Cache-Control"] == "private, max-age=300, no-transform"
    assert r.headers["Access-Control-Allow-Origin"] == "*" and r.headers["X-Content-Type-Options"] == "nosniff"
    # Its own files alone: not the hosts it asks for, not the pictures in Notes, and no other try. No origin in a tab either.
    assert f"connect-src {own};" in csp and f"img-src {own} data: blob:;" in csp and "api.example.com" not in csp
    assert f"script-src {own} 'wasm-unsafe-eval';" in csp and "sandbox allow-scripts allow-forms;" in csp
    assert "frame-ancestors https://notes.example.test" in csp and "notes-api" not in csp
    js = page(client, info, "js/app.js")
    assert js.data == b"1" and js.headers["Cache-Control"] == "private, max-age=7200"
    for path in ("module.json", "/module.json", "./module.json", "js/", "missing.js", "../", "../../test.db", "%2e%2e/x.js"):
        assert page(client, info, path).status_code == 404, path
    for path in ("/_try/", f"/_try/{'0' * 32}/", f"/_try/{'0' * 31}/index.html", own.removeprefix(EXT)[:-1]):
        assert client.get(path, headers=HOST).status_code == 404, path
    assert client.get(own.removeprefix(EXT)).status_code == 404  # not at the API's address

    # The same zip is at the same address, for everyone and after it has been installed. Another one, or another server, isn't.
    made_at = os.stat(os.path.join(folders(app), own.split("/")[-2], "main.html")).st_ino
    assert tried(client, admin_h, data)["base"] == own
    assert os.stat(os.path.join(folders(app), own.split("/")[-2], "main.html")).st_ino == made_at
    assert tried(client, admin_h, water())["base"] != own
    app.config["SECRET_KEY"] = "another"
    assert tried(client, admin_h, data)["base"] != own


def test_a_module_that_makes_modules(client, admin_h, app):  # noqa: F811
    info = tried(client, admin_h, package(manifest(optionalPermissions=["packages"])))
    assert f"script-src {info['base']} 'wasm-unsafe-eval' blob:;" in page(client, info).headers["Content-Security-Policy"]


def test_what_someone_asked_for(client, admin_h, user_h, maker):
    row = asked(client, user_h)
    r = client.post("/api/admin/module-tries", headers=admin_h, json={"asked": row["ask"]})
    assert r.status_code == 201 and r.get_json()["info"]["id"] == "water" and page(client, r.get_json()["info"]).status_code == 200
    assert client.post("/api/admin/module-tries", headers=user_h, json={"asked": row["ask"]}).status_code == 403
    assert start(client, user_h, water()).status_code == 403
    decide(client, admin_h, row["ask"], "decline")
    r = client.post("/api/admin/module-tries", headers=admin_h, json={"asked": row["ask"]})
    assert (r.status_code, r.get_json()["code"]) == (404, "gone")


def test_what_cannot_be_tried(client, admin_h, app):  # noqa: F811
    r = start(client, admin_h, b"nope")
    assert (r.status_code, r.get_json()["code"]) == (422, "bad_package") and "isn't a zip" in r.get_json()["error"]
    for body in ({}, {"asked": 1}):
        assert client.post("/api/admin/module-tries", headers=admin_h, json=body).status_code == 400
    assert not os.path.exists(folders(app))
    app.config["MODULES_EXT_ORIGIN"] = None
    assert "base" not in tried(client, admin_h, water())  # the app says that it can't be opened, as for an installed one


def test_tidied_after_two_hours_and_past_ten(client, admin_h, app):  # noqa: F811
    def age(info, seconds):
        folder = os.path.join(folders(app), info["base"].split("/")[-2])
        os.utime(folder, (time.time() - seconds,) * 2)

    def there():
        return [page(client, info).status_code == 200 for info in infos]

    infos = [tried(client, admin_h, water(f"1.0.{i}")) for i in range(10)]
    for i, info in enumerate(infos):
        age(info, 600 - i)
    again = tried(client, admin_h, water("1.0.0"))  # counts from now again
    assert again == infos[0] and there() == [True] * 10
    infos.append(tried(client, admin_h, water("1.0.10")))
    assert there() == [True, False] + [True] * 9
    for info in infos[2:6]:
        age(info, 7300)
    with app.app_context():
        rpc.prune(utcnow())
        db.session.commit()
    assert there() == [True] + [False] * 5 + [True] * 5
    # What is installed isn't touched.
    install(client, admin_h, package())
    tried(client, admin_h, package())
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    assert len(os.listdir(folders(app))) == 7


def test_tidying_waits_without_keeping_anyone_from_saving(client, admin_h, app):  # noqa: F811
    """The hourly tidying has written something already when somebody is just installing a module, who has to write too."""
    from app.modules.custom import _one_at_a_time, tries

    os.makedirs(folders(app))
    first, go, left = threading.Event(), threading.Event(), []

    def save(key):
        db.session.add(AppSetting(key=key, value="1"))
        db.session.flush()

    def installing():
        with app.app_context(), _one_at_a_time():
            first.set()
            go.wait(5)
            time.sleep(0.2)
            save("installing")
            db.session.commit()
            left.append("saved")

    other = threading.Thread(target=installing)
    other.start()
    with app.app_context():
        assert first.wait(5)
        save("tidying")
        go.set()
        tries.tidy()
        assert left == ["saved"]
    other.join()
