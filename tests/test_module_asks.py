"""Asking an admin to install a module (app/modules/custom/asked.py): what the person sees, what the admin sees, and the zips."""
import io
import os
import time
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import ModuleAsk, utcnow
from app.modules.custom import rpc

from .conftest import login
from .test_custom_modules import app, install, manifest, me_module, package  # noqa: F401
from .test_module_packages import _limits, maker, offer  # noqa: F401
from .test_module_rpc import allow, call


def water(version="1.0.0", **kw):
    return package(manifest(id="water", name="Water", name_localized={"ja": "水"}, version=version, **kw))


def ask(client, h, data=None, words="", mid="maker"):
    return client.post(f"/api/ext/{mid}/packages/ask", headers=h,
                       data={"file": (io.BytesIO(data or water()), "x.zip"), "words": words})


def asked(client, h, *args, **kw):
    r = ask(client, h, *args, **kw)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["result"]["asked"]


def waiting(client, admin_h):
    return client.get("/api/admin/module-asks", headers=admin_h).get_json()["asked"]


def decide(client, admin_h, which, how, **body):
    return client.post(f"/api/admin/module-asks/{which}/{how}", headers=admin_h, json=body)


def mine(client, h):
    return client.get("/api/auth/me", headers=h).get_json().get("asked", [])


def zips(app):
    folder = os.path.join(app.config["MODULES_DIR"], "_asked")
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


@pytest.fixture
def bob_h(client, maker):
    client.post("/api/auth/register", json={"username": "bob", "password": "secret1", "display_name": "Bob B."})
    h = login(client, "bob", "secret1")
    allow(client, h, "maker")
    return h


def test_asked_and_installed(client, admin_h, user_h, maker, app):  # noqa: F811
    me = client.get("/api/auth/me", headers=user_h).get_json()
    assert "asked" not in me and "asks_waiting" not in me  # most people never ask
    data = water(optionalPermissions=["storage"])
    assert offer(client, user_h, data).get_json()["result"]["asked"] is None
    row = asked(client, user_h, data, "  For the plants\nat home ")
    assert (row["id"], row["name"], row["name_localized"], row["version"]) == ("water", "Water", {"ja": "水"}, "1.0.0")
    assert (row["state"], row["answer"], row["decided_at"], row["seen"]) == ("waiting", "", None, False)
    assert mine(client, user_h) == [row] and offer(client, user_h, data).get_json()["result"]["asked"] == row
    assert client.get("/api/admin/module-asks", headers=user_h).status_code == 403
    assert decide(client, user_h, row["ask"], "install").status_code == 403

    # The admin sees everything that is in it, without the zip being read again.
    signed_in = client.post("/api/auth/login", json={"username": "admin", "password": "adminpass"}).get_json()["user"]
    assert signed_in["asks_waiting"] == 1 and "asked" not in signed_in
    [card] = waiting(client, admin_h)
    assert (card["ask"], card["id"], card["via"], card["words"]) == (row["ask"], "water", "maker", "For the plants\nat home")
    assert card["by"]["name"] == "alice" and card["file"] is True and card["size"] == len(data)
    assert card["permissions"] == ["notes.read"] and card["optional"] == ["storage"] and len(card["slots"]) == 2
    assert (card["code"], card["installed"]) == (None, None) and "sha256" not in card

    r = decide(client, admin_h, row["ask"], "install", on=True)
    assert r.status_code == 201, r.get_json()
    done = r.get_json()
    assert done["installed"] == {"id": "water", "version": "1.0.0"} and done["asked"] == [] and zips(app) == []
    assert next(m for m in done["modules"] if m["id"] == "water")["policy"] == "available"
    assert me_module(client, user_h, "water")["enabled"] is True and me_module(client, admin_h, "water")["enabled"] is False
    [now] = mine(client, user_h)
    assert now["state"] == "installed" and now["decided_at"] and now["seen"] is False
    assert "asks_waiting" not in client.get("/api/auth/me", headers=admin_h).get_json()
    # Said once, then only on the list, until the person takes it off.
    told = {"asks": [row["ask"]]}
    assert client.post("/api/module-asks/seen", headers=user_h, json=told).get_json()["asked"] == [{**now, "seen": True}]
    r = client.delete(f"/api/module-asks/{row['ask']}", headers=user_h)
    assert r.get_json() == {"asked": []} and mine(client, user_h) == []
    assert client.delete(f"/api/module-asks/{row['ask']}", headers=user_h).get_json()["code"] == "gone"


def test_asking_again_takes_the_place_of_the_first(client, admin_h, user_h, maker, app):  # noqa: F811
    first = asked(client, user_h)
    second = asked(client, user_h, water("1.1.0"), "better")
    assert second["ask"] != first["ask"] and mine(client, user_h) == [second]
    assert zips(app) == [f"{second['ask']}.zip"]
    for how in ("install", "decline"):  # never something else than what the admin looked at
        r = decide(client, admin_h, first["ask"], how)
        assert (r.status_code, r.get_json()["code"]) == (404, "gone")
    assert me_module(client, user_h, "water") is None

    r = decide(client, admin_h, second["ask"], "decline", answer=" Not now, sorry ")
    assert r.status_code == 200 and r.get_json() == {"asked": []} and zips(app) == []
    [now] = mine(client, user_h)
    assert (now["state"], now["answer"], now["version"]) == ("declined", "Not now, sorry", "1.1.0")
    assert decide(client, admin_h, second["ask"], "install").get_json()["code"] == "gone"
    # And once more, with the very same zip.
    third = asked(client, user_h, water("1.1.0"))
    assert third["state"] == "waiting" and third["answer"] == "" and mine(client, user_h) == [third]


def test_only_what_was_told_counts_as_seen(client, admin_h, user_h, bob_h):
    """An admin may answer another one while the app says how the first was decided."""
    first, second = asked(client, user_h), asked(client, user_h, package(manifest(id="tea")))
    others = asked(client, bob_h)
    for row in (first, second, others):
        decide(client, admin_h, row["ask"], "decline")

    def seen(asks):
        return client.post("/api/module-asks/seen", headers=user_h, json={"asks": asks})
    assert {a["ask"]: a["seen"] for a in seen([first["ask"], others["ask"], 7]).get_json()["asked"]} == {
        first["ask"]: True, second["ask"]: False}
    assert mine(client, bob_h)[0]["seen"] is False
    assert seen("all").status_code == client.post("/api/module-asks/seen", headers=user_h).status_code == 400
    assert [a["seen"] for a in seen([second["ask"]]).get_json()["asked"]] == [True, True]


def test_taking_it_back(client, admin_h, user_h, bob_h, app):  # noqa: F811
    row = asked(client, user_h)
    assert client.delete(f"/api/module-asks/{row['ask']}", headers=bob_h).status_code == 404  # not theirs
    assert client.delete(f"/api/module-asks/{row['ask']}", headers=user_h).get_json() == {"asked": []}
    assert waiting(client, admin_h) == [] and zips(app) == []


def test_what_can_be_asked_for(client, admin_h, user_h, maker, app):  # noqa: F811
    r = ask(client, user_h, b"nope")
    assert (r.status_code, r.get_json()["code"]) == (422, "bad_package")
    assert ask(client, user_h, words="x" * 301).status_code == 400
    assert client.post("/api/ext/maker/packages/ask", headers=user_h, data={"words": "x"}).status_code == 400
    install(client, admin_h, water("1.2.0"))
    for version, code in (("1.2.0", "same_version"), ("1.1.0", "older")):
        r = ask(client, user_h, water(version))
        assert (r.status_code, r.get_json()["code"]) == (409, code)
    # Only through a module that may, for someone who let it.
    install(client, admin_h, package(manifest(permissions=["storage"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    assert ask(client, user_h, mid="kanban").get_json()["code"] == "not_declared"
    allow(client, user_h, "maker", on=False)
    assert ask(client, user_h).get_json()["code"] == "consent_needed"
    assert ask(client, None).status_code == 401 and zips(app) == []


def test_a_new_line_counts_as_one(client, admin_h, user_h, maker):
    words = "For our team\r\n" * 20 + "x" * 39 + "\r\n"  # (as browsers send a form: 300 in the field)
    asked(client, user_h, words=words)
    assert waiting(client, admin_h)[0]["words"] == "For our team\n" * 20 + "x" * 39
    assert ask(client, user_h, words="x\r\n" * 150 + "xx").status_code == 400


def test_how_much_may_wait(client, admin_h, user_h, bob_h, app):  # noqa: F811
    app.config["MODULE_ASKS_PER_PERSON"] = 2
    asked(client, user_h)
    asked(client, user_h, package(manifest(id="tea")))
    r = ask(client, user_h, package(manifest(id="rice")))
    assert (r.status_code, r.get_json()["code"]) == (409, "too_many_asked")
    assert r.get_json()["error"] == "Too many requests. Take one back first."
    asked(client, user_h, water("1.0.1"))  # in the place of one of them
    asked(client, bob_h)
    with app.app_context():
        together = db.session.query(db.func.sum(ModuleAsk.size)).scalar()
    app.config["MODULE_ASKED_MB"] = (together + 10) / 2**20
    r = ask(client, bob_h, package(manifest(id="rice")))
    assert (r.status_code, r.get_json()["code"]) == (409, "asked_full")
    asked(client, bob_h, water("1.0.1"))
    decide(client, admin_h, waiting(client, admin_h)[0]["ask"], "decline")
    asked(client, bob_h, package(manifest(id="rice")))  # decided ones take no room
    assert len(zips(app)) == 3


def test_nobody_takes_the_room_of_all(client, user_h, bob_h, app):  # noqa: F811
    app.config["MODULE_ASKED_MB_PER_PERSON"] = len(water()) * 1.5 / 2**20
    asked(client, user_h)
    r = ask(client, user_h, package(manifest(id="tea")))
    assert (r.status_code, r.get_json()["code"]) == (409, "too_many_asked")
    asked(client, user_h, water("1.0.1"))  # in the place of the first
    asked(client, bob_h, package(manifest(id="tea")))
    app.config["MODULE_ASKED_MB_PER_PERSON"] = 0  # one alone may be as large as a module can be
    asked(client, user_h, water("1.0.2"))


def test_a_question_before_it_takes_the_place_of_something(client, admin_h, user_h, maker):
    row = asked(client, user_h, water("1.1.0"), "please")
    install(client, admin_h, water("1.2.0"))
    client.put("/api/admin/modules/water", headers=admin_h, json={"policy": "always_on"})
    [card] = waiting(client, admin_h)
    assert card["code"] == "older" and card["installed"]["version"] == "1.2.0"
    r = decide(client, admin_h, row["ask"], "install")
    about = r.get_json()
    assert r.status_code == 409 and (about["code"], about["name"], about["version"], about["installed"]) == (
        "older", "Water", "1.1.0", "1.2.0") and about["name_localized"] == {"ja": "水"}
    assert mine(client, user_h)[0]["state"] == "waiting"
    r = decide(client, admin_h, row["ask"], "install", sure=True, on=True)
    assert r.status_code == 201 and me_module(client, user_h, "water")["custom"]["version"] == "1.1.0"
    assert next(m for m in r.get_json()["modules"] if m["id"] == "water")["policy"] == "always_on"


def test_what_it_replaces_has_its_own_name(client, admin_h, user_h, maker):
    """A zip can call itself what it likes; what matters is whose place it takes."""
    install(client, admin_h, water("1.0.0"))
    data = package(manifest(id="water", name="Recipes", version="1.0.1"))
    asked(client, user_h, data)
    [card] = waiting(client, admin_h)
    runs = {"version": "1.0.0", "name": "Water", "name_localized": {"ja": "水"}, "permissions": ["notes.read"]}
    assert (card["name"], card["id"], card["installed"]) == ("Recipes", "water", runs)
    install(client, admin_h, water("1.0.1"))
    about = decide(client, admin_h, card["ask"], "install").get_json()
    assert (about["code"], about["name"], about["id"], about["runs"]) == ("same_version", "Recipes", "water", {**runs, "version": "1.0.1"})


def test_the_same_zip_installed_another_way(client, admin_h, user_h, bob_h, app):  # noqa: F811
    data = water("1.1.0")
    asked(client, user_h, data)
    asked(client, bob_h, data)
    other = asked(client, bob_h, package(manifest(id="tea")))
    install(client, admin_h, water("1.0.0"))  # another version: they wait on
    assert [c["by"]["name"] for c in waiting(client, admin_h)] == ["alice", "Bob B.", "Bob B."]
    assert waiting(client, admin_h)[0]["installed"]["version"] == "1.0.0"
    install(client, admin_h, data)
    assert mine(client, user_h)[0]["state"] == "installed"
    assert [(a["id"], a["state"]) for a in mine(client, bob_h)] == [("tea", "waiting"), ("water", "installed")]
    assert zips(app) == [f"{other['ask']}.zip"]


def test_two_admins_at_once(client, admin_h, user_h, maker, monkeypatch):
    """The other one was quicker, after this one's request had read the zip: no question whether to install it again."""
    from app.modules.custom import asked as module

    data = water()
    row = asked(client, user_h, data)
    read = module.zip_of

    def then_installed(ask_id):
        out = read(ask_id)
        monkeypatch.undo()
        assert install(client.application.test_client(), admin_h, data).status_code == 201
        return out
    monkeypatch.setattr(module, "zip_of", then_installed)
    r = decide(client, admin_h, row["ask"], "install")
    assert (r.status_code, r.get_json()["code"]) == (404, "gone")
    assert mine(client, user_h)[0]["state"] == "installed"


def test_installed_while_somebody_asks(client, admin_h, user_h, maker, monkeypatch, app):  # noqa: F811
    """Nobody would ever answer a request for what runs already."""
    from app.modules import custom

    data, read = water(), custom.look_at

    def then_installed(*args):
        out = read(*args)
        monkeypatch.undo()
        assert install(client.application.test_client(), admin_h, data).status_code == 201
        return out
    monkeypatch.setattr(custom, "look_at", then_installed)
    r = ask(client, user_h, data)
    assert (r.status_code, r.get_json()["code"]) == (409, "same_version")
    assert r.get_json()["error"] == "Water is already installed"
    assert mine(client, user_h) == [] and zips(app) == []


def test_asked_for_again_at_the_same_moment(client, user_h, maker, at_once):
    """The next request takes its place before this one is answered."""
    with at_once(db.session, "commit", "DELETE FROM module_asks"):
        row = asked(client, user_h)
    assert (row["id"], row["state"], row["seen"]) == ("water", "waiting", False) and row["asked_at"]
    assert mine(client, user_h) == []


def test_the_file_is_missing(client, admin_h, user_h, maker, app):  # noqa: F811
    row = asked(client, user_h)
    os.remove(os.path.join(app.config["MODULES_DIR"], "_asked", f"{row['ask']}.zip"))
    assert waiting(client, admin_h)[0]["file"] is False
    r = decide(client, admin_h, row["ask"], "install")
    assert (r.status_code, r.get_json()["code"]) == (410, "no_file")
    assert r.get_json()["error"] == "Its file is gone. alice can ask again."
    assert decide(client, admin_h, row["ask"], "decline").status_code == 200


def test_a_module_sees_what_came_from_it(client, admin_h, user_h, maker):
    install(client, admin_h, package(manifest(id="maker2", permissions=["packages"])))
    client.put("/api/admin/modules/maker2", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h, "maker2")
    asked(client, user_h)
    asked(client, user_h, package(manifest(id="tea")))
    asked(client, user_h, package(manifest(id="rice")), mid="maker2")
    assert [a["id"] for a in mine(client, user_h)] == ["rice", "tea", "water"]
    r = call(client, user_h, "packages.asked", mid="maker").get_json()["result"]["asked"]
    assert [a["id"] for a in r] == ["tea", "water"] and "ask" not in r[0] and r[0]["state"] == "waiting"
    assert [a["id"] for a in call(client, user_h, "packages.asked", mid="maker2").get_json()["result"]["asked"]] == ["rice"]
    assert call(client, admin_h, "packages.asked", mid="maker").get_json()["result"] == {"asked": []}
    # The module may go; what was asked for stays.
    client.delete("/api/admin/modules/packages/maker2", headers=admin_h)
    assert len(mine(client, user_h)) == 3 and len(waiting(client, admin_h)) == 3


def test_zips_go_with_the_person(client, admin_h, user_h, bob_h, app):  # noqa: F811
    asked(client, user_h)
    kept = asked(client, bob_h)
    r = client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"})
    assert r.status_code == 200 and zips(app) == [f"{kept['ask']}.zip"]
    assert [c["by"]["name"] for c in waiting(client, admin_h)] == ["Bob B."]


def test_tidied_once_an_hour(client, admin_h, user_h, maker, app):  # noqa: F811
    first = asked(client, user_h)
    decide(client, admin_h, first["ask"], "decline")
    row = asked(client, user_h, package(manifest(id="tea")))
    folder = os.path.join(app.config["MODULES_DIR"], "_asked")
    for name, age in (("old.zip", 4000), ("new.zip", 10), (f"{row['ask']}.zip", 4000), ("cut.zip.part", 4000)):
        with open(os.path.join(folder, name), "ab"):
            pass
        os.utime(os.path.join(folder, name), (time.time() - age,) * 2)
    with app.app_context():
        rpc.prune(utcnow() + timedelta(days=89))
        db.session.commit()
    assert zips(app) == sorted(["new.zip", f"{row['ask']}.zip"]) and len(mine(client, user_h)) == 2
    with app.app_context():
        rpc.prune(utcnow() + timedelta(days=91))
        db.session.commit()
    assert [a["ask"] for a in mine(client, user_h)] == [row["ask"]]  # one that waits stays, however long
