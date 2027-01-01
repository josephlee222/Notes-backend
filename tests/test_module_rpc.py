"""Custom modules calling the server for the signed-in person (app/modules/custom/rpc.py): consent, permissions,
the note methods, limits and the audit."""
import time

import pytest

from app.extensions import db
from app.models import ModuleAudit
from app.modules.custom import rpc

from .test_custom_modules import EXT, HOST, app, install, manifest, me_module, package  # noqa: F401

PERMS = ["notes.read", "notes.write", "labels.read"]


@pytest.fixture(autouse=True)
def _limits():
    rpc.reset_limits()
    yield
    rpc.reset_limits()


@pytest.fixture
def board(client, admin_h):
    assert install(client, admin_h, package(manifest(permissions=PERMS))).status_code == 201
    assert client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"}).status_code == 200
    return "kanban"


def call(client, h, method, mid="kanban", **params):
    return client.post(f"/api/ext/{mid}/rpc", headers=h, json={"method": method, "params": params})


def allow(client, h, mid="kanban", on=True):
    """What the web app does when the person presses Allow (or takes it back)."""
    shown = {"permissions": me_module(client, h, mid)["custom"]["permissions"]} if on else {}
    r = client.post(f"/api/modules/{mid}/consent", headers=h, json={"allow": on, **shown})
    assert r.status_code == 200, r.get_json()
    return next(m for m in r.get_json() if m["id"] == mid)


def test_consent_is_needed_then_recorded(client, user_h, board):
    assert me_module(client, user_h, "kanban")["custom"]["granted"] == []
    r = call(client, user_h, "notes.list")
    assert r.status_code == 403 and r.get_json()["code"] == "consent_needed"
    assert r.get_json()["permission"] == "notes.read"
    assert allow(client, user_h)["custom"]["granted"] == sorted(PERMS)
    r = call(client, user_h, "notes.list")
    assert r.status_code == 200 and r.get_json()["result"] == {"notes": [], "total": 0}
    # Taking it back refuses again.
    assert allow(client, user_h, on=False)["custom"]["granted"] == []
    assert call(client, user_h, "notes.list").status_code == 403


def test_update_asking_for_more_needs_consent_again(client, admin_h, user_h, board):
    allow(client, user_h)
    m = manifest(version="1.1.0", permissions=PERMS + ["storage"])
    assert install(client, admin_h, package(m)).status_code == 201
    entry = me_module(client, user_h, "kanban")["custom"]
    assert "storage" in entry["permissions"] and "storage" not in entry["granted"]
    assert call(client, user_h, "notes.list").status_code == 200  # what was agreed still works


def test_only_what_was_on_the_screen_is_granted(client, admin_h, user_h):
    """The module is updated while someone looks at the question of the version before."""
    def answer(**body):
        r = client.post("/api/modules/kanban/consent", headers=user_h, json={"allow": True, **body})
        return r, me_module(client, user_h, "kanban")["custom"]["granted"]

    install(client, admin_h, package(manifest(permissions=["labels.read"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    install(client, admin_h, package(manifest(version="1.1.0", permissions=["labels.read", "notes.read"])))
    r, got = answer(permissions=["labels.read"])
    assert r.status_code == 409 and r.get_json()["code"] == "consent_changed" and got == []
    now = next(m for m in r.get_json()["modules"] if m["id"] == "kanban")["custom"]
    assert now["permissions"] == ["labels.read", "notes.read"] and now["version"] == "1.1.0"
    # A web app that doesn't say what it showed: the same, as long as the last update asked for more.
    r, got = answer()
    assert r.status_code == 409 and got == []
    r, got = answer(permissions=["labels.read", "notes.read"])
    assert r.status_code == 200 and got == ["labels.read", "notes.read"]
    # An update that asks for one thing more shows only that; what was agreed before still counts.
    install(client, admin_h, package(manifest(version="1.2.0", permissions=["labels.read", "notes.read", "storage"])))
    r, got = answer(permissions=["storage"])
    assert r.status_code == 200 and got == ["labels.read", "notes.read", "storage"]
    # Taken back on another device while that question was open: what the screen showed isn't enough any more.
    answer(allow=False)
    r, got = answer(permissions=["storage"])
    assert r.status_code == 409 and got == []
    # One that asks for less: nothing on the screen goes further than it asks, and no more is kept than it asks.
    install(client, admin_h, package(manifest(version="1.3.0", permissions=["notes.read"])))
    r, got = answer(permissions=["labels.read", "notes.read", "storage", "made.up"])
    assert r.status_code == 200 and got == ["notes.read"]
    # Without a list, when the last update asked for nothing new: as it always was.
    answer(allow=False)
    r, got = answer()
    assert r.status_code == 200 and got == ["notes.read"]
    assert answer(permissions="notes.read")[0].status_code == 400


def test_optional_permissions_are_allowed_one_by_one(client, admin_h, user_h):
    def answer(**body):
        r = client.post("/api/modules/kanban/consent", headers=user_h, json=body)
        return r.status_code, me_module(client, user_h, "kanban")["custom"]["granted"]

    def update(version, needs, later):
        m = manifest(version=version, permissions=needs, optionalPermissions=later)
        assert install(client, admin_h, package(m)).status_code == 201

    update("1.0.0", ["storage"], ["notes.read", "labels.read", "uploads"])
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    # What it needs comes first, and nothing of the rest comes with it.
    r = client.post("/api/modules/kanban/consent", headers=user_h, json={"allow": True, "optional": ["notes.read"]})
    assert r.status_code == 409 and r.get_json()["code"] == "consent_changed" and r.get_json()["modules"]
    assert allow(client, user_h)["custom"]["granted"] == ["storage"]
    r = call(client, user_h, "notes.list")
    assert r.status_code == 403 and r.get_json()["code"] == "consent_needed" and r.get_json()["permission"] == "notes.read"
    assert answer(allow=True, optional=["notes.read", "labels.read"]) == (200, ["labels.read", "notes.read", "storage"])
    assert call(client, user_h, "notes.list").status_code == 200
    # A yes to all it needs, given again, keeps them. One taken back leaves the others.
    assert answer(allow=True, permissions=["storage"]) == (200, ["labels.read", "notes.read", "storage"])
    assert answer(allow=False, optional=["labels.read"]) == (200, ["notes.read", "storage"])
    assert call(client, user_h, "labels.list").get_json()["code"] == "consent_needed"
    # Only what it may ask for, and never everything by mistake.
    assert answer(allow=True, optional=["notes.write"]) == (409, ["notes.read", "storage"])
    for wrong in ([], "labels.read", [1], {"labels.read": True}):
        assert answer(allow=False, optional=wrong) == (400, ["notes.read", "storage"])

    # An update that needs one of them asks only those who hadn't allowed it, one that drops it takes it away.
    update("1.1.0", ["storage", "notes.read"], ["uploads"])
    entry = me_module(client, user_h, "kanban")["custom"]
    assert set(entry["permissions"]) <= set(entry["granted"]) and entry["optional"] == ["uploads"]
    assert answer(allow=True, optional=["uploads", "notes.read"]) == (200, ["notes.read", "storage", "uploads"])
    update("1.2.0", ["storage"], ["labels.read"])
    assert call(client, user_h, "notes.list").get_json()["code"] == "not_declared"
    assert answer(allow=True, optional=["uploads"])[0] == 409
    assert answer(allow=True, optional=["labels.read"]) == (200, ["labels.read", "storage"])
    update("1.3.0", ["storage", "labels.read", "notes.read"], [])
    assert answer(allow=True, permissions=["storage"])[0] == 409
    assert answer(allow=False) == (200, [])


def test_another_website_is_asked_about(client, admin_h, user_h, board):
    allow(client, user_h)
    sites = ["https://api.example.com", "https://files.example.com:8443", "https://api.example.com"]
    install(client, admin_h, package(manifest(version="1.1.0", permissions=PERMS, network=sites[:1])))
    entry = me_module(client, user_h, "kanban")["custom"]
    assert entry["permissions"] == [*sorted(PERMS), "network:api.example.com"]
    assert entry["granted"] == sorted(PERMS)
    allow(client, user_h)
    install(client, admin_h, package(manifest(version="1.2.0", permissions=PERMS, network=sites)))
    entry = me_module(client, user_h, "kanban")["custom"]
    assert [p for p in entry["permissions"] if p not in entry["granted"]] == ["network:files.example.com:8443"]
    # An update without anything new asks nothing.
    allow(client, user_h)
    install(client, admin_h, package(manifest(version="1.2.1", permissions=PERMS, network=sites[:2])))
    entry = me_module(client, user_h, "kanban")["custom"]
    assert set(entry["permissions"]) == set(entry["granted"])


def test_undeclared_permission_and_unknown_method(client, admin_h, user_h):
    install(client, admin_h, package(manifest(permissions=["labels.read"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "always_on"})
    allow(client, user_h)
    r = call(client, user_h, "notes.get", id="x")
    assert r.status_code == 403 and r.get_json()["code"] == "not_declared"
    assert call(client, user_h, "labels.list").status_code == 200
    r = call(client, user_h, "files.delete")
    assert r.status_code == 404 and r.get_json()["code"] == "unknown_method"
    assert client.post("/api/ext/kanban/rpc", headers=user_h, json={"params": {}}).status_code == 400


def test_off_missing_and_signed_out(client, admin_h, user_h, board):
    allow(client, user_h)
    client.put("/api/modules/kanban", headers=user_h, json={"enabled": False})
    r = call(client, user_h, "notes.list")
    assert r.status_code == 403 and r.get_json()["code"] == "module_disabled"
    assert call(client, user_h, "notes.list", mid="nope").status_code == 404
    assert client.post("/api/ext/kanban/rpc", json={"method": "notes.list"}).status_code == 401
    # The module origin can't reach the API.
    assert client.post("/api/ext/kanban/rpc", headers={**user_h, **HOST},
                       json={"method": "notes.list"}).status_code in (404, 405)


def test_notes_methods(client, user_h, admin_h, board):
    allow(client, user_h)
    r = call(client, user_h, "notes.create", title="Card", content="Do it", tags=["Board/To do"])
    assert r.status_code == 200, r.get_json()
    note = r.get_json()["result"]["note"]
    assert note["title"] == "Card" and note["tags"] == ["Board/To do"] and note["content"] == "Do it"
    listed = call(client, user_h, "notes.list", label="Board/To do").get_json()["result"]
    assert listed["total"] == 1 and listed["notes"][0]["excerpt"] == "Do it" and "content" not in listed["notes"][0]
    got = call(client, user_h, "notes.get", id=note["id"]).get_json()["result"]["note"]
    assert got["content"] == "Do it"

    r = call(client, user_h, "notes.update", id=note["id"], updated_at=got["updated_at"], tags=["Board/Done"])
    assert r.status_code == 200 and r.get_json()["result"]["note"]["tags"] == ["Board/Done"]
    # The same updated_at again is stale now.
    r = call(client, user_h, "notes.update", id=note["id"], updated_at=got["updated_at"], title="Late")
    assert r.status_code == 409 and r.get_json()["code"] == "conflict"
    assert r.get_json()["note"]["tags"] == ["Board/Done"]
    # Only note fields; bad types refused.
    assert call(client, user_h, "notes.update", id=note["id"], pinned="yes").status_code == 400
    assert call(client, user_h, "notes.update", id=note["id"], user_id=1).status_code == 400
    assert call(client, user_h, "notes.list", limit=500).status_code == 400

    labels = call(client, user_h, "labels.list").get_json()["result"]["labels"]
    assert {"name": "Board/Done", "count": 1} in labels

    # Text changes from a module save a version named after it.
    call(client, user_h, "notes.update", id=note["id"], content="Done it")
    versions = client.get(f"/api/notes/{note['id']}/versions", headers=user_h).get_json()["versions"]
    assert any("Kanban (module)" in (v.get("source") or "") for v in versions)

    # Someone else's note is not found.
    other = client.post("/api/notes", headers=admin_h, json={"title": "Admin's"}).get_json()
    assert call(client, user_h, "notes.get", id=other["id"]).status_code == 404


def test_locked_notes_stay_closed(client, user_h, board):
    allow(client, user_h)
    n = client.post("/api/notes", headers=user_h, json={"title": "Secret", "content": "x", "locked": True}).get_json()
    listed = call(client, user_h, "notes.list").get_json()["result"]["notes"]
    row = next(x for x in listed if x["id"] == n["id"])
    assert row["locked"] is True and row["title"] is None and "excerpt" not in row
    r = call(client, user_h, "notes.get", id=n["id"])
    assert r.status_code == 403 and r.get_json()["code"] == "locked"
    assert call(client, user_h, "notes.update", id=n["id"], title="x").status_code == 403


def test_rate_limit_and_audit(client, app, user_h, admin_h, board):
    allow(client, user_h)
    app.config["MODULE_CALLS_PER_MINUTE"] = 3
    for _ in range(3):
        assert call(client, user_h, "labels.list").status_code == 200
    r = call(client, user_h, "labels.list")
    assert r.status_code == 429 and r.get_json()["code"] == "rate_limited"
    app.config["MODULE_CALLS_PER_MINUTE"] = 240
    app.config["MODULE_WRITES_PER_MINUTE"] = 1
    assert call(client, user_h, "notes.create", title="a").status_code == 200
    assert call(client, user_h, "notes.create", title="b").status_code == 429

    audit = client.get("/api/admin/modules/kanban/audit", headers=admin_h).get_json()
    outcomes = [c["outcome"] for c in audit["calls"]]
    assert outcomes.count("ok") == 4 and outcomes.count("limited") == 2
    assert all(c["user"] == "alice" for c in audit["calls"])
    assert audit["kept_days"] == app.config["MCP_AUDIT_RETENTION_DAYS"]
    assert client.get("/api/admin/modules/kanban/audit", headers=user_h).status_code == 403
    with app.app_context():
        assert db.session.query(ModuleAudit).count() == 6


def test_remove_drops_grants(client, admin_h, user_h, board):
    allow(client, user_h)
    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    r = call(client, user_h, "labels.list")
    assert (r.status_code, r.get_json()["code"]) == (404, "no_module")  # how a page of it that is open finds out
    r = client.post("/api/modules/kanban/consent", headers=user_h, json={"allow": True})
    assert (r.status_code, r.get_json()["code"]) == (404, "no_module")
    install(client, admin_h, package(manifest(permissions=PERMS)))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    assert me_module(client, user_h, "kanban")["custom"]["granted"] == []


def test_module_files_allow_any_origin(client, board):
    r = client.get("/kanban/1.0.0/app.js", headers=HOST)
    assert r.headers["Access-Control-Allow-Origin"] == "*"


# ---- Host API 2 -------------------------------------------------------------------------------------------------------

def test_host_api_2_installs(client, admin_h):
    assert install(client, admin_h, package(manifest(hostApi=2))).status_code == 201
    assert install(client, admin_h, package(manifest(version="1.0.1", hostApi=3))).status_code == 422


def make(client, h, **kw):
    return client.post("/api/notes", headers=h, json=kw).get_json()


def test_list_nested_labels_tasks_and_dates(client, user_h, board):
    allow(client, user_h)
    make(client, user_h, title="Todo", tags=["Board/To do"], reminder_at="2027-01-04T01:00:00Z",
         content="- [ ] Later 📅 2027-02-01\n- [ ] Soon 📅 2027-01-02\n- [x] Past 📅 2026-01-01\ntext")
    make(client, user_h, title="Deep", tags=["board/Doing/Now"])
    make(client, user_h, title="Plain", tags=["Board"])
    make(client, user_h, title="Other", tags=["Boardroom", "My Board/x"])
    make(client, user_h, title="Japanese", tags=["仕事/進行中"])

    def titles(**p):
        return sorted(n["title"] for n in call(client, user_h, "notes.list", **p).get_json()["result"]["notes"])

    assert titles(label="Board", nested=True) == ["Deep", "Plain", "Todo"]
    assert titles(label="Board") == ["Plain"]
    assert titles(label="仕事", nested=True) == ["Japanese"]
    # Note templates aren't in the app's lists of notes either.
    template = client.post("/api/notes", headers=user_h, json={"title": "Card", "tags": ["Board/To do"], "is_template": True})
    assert template.status_code == 201 and titles(label="Board", nested=True) == ["Deep", "Plain", "Todo"]
    assert titles(label="Board", nested=True, templates=True) == ["Card", "Deep", "Plain", "Todo"]
    notes = call(client, user_h, "notes.list", templates=True).get_json()["result"]["notes"]
    assert [n["title"] for n in notes if n["template"]] == ["Card"]
    assert call(client, user_h, "notes.get", id=template.get_json()["id"]).get_json()["result"]["note"]["template"] is True
    assert call(client, user_h, "notes.list", templates=1).status_code == 400
    assert titles(label="Bo_rd", nested=True) == [] and titles(label="%", nested=True) == []
    assert call(client, user_h, "notes.list", nested="yes").status_code == 400
    assert call(client, user_h, "notes.list", limit=200).status_code == 200

    n = next(x for x in call(client, user_h, "notes.list", label="Board", nested=True).get_json()["result"]["notes"]
             if x["title"] == "Todo")
    assert n["tasks"] == {"done": 1, "total": 3} and n["due"] == "2027-01-02"
    assert n["reminder_at"].startswith("2027-01-04T01:00:00")
    plain = call(client, user_h, "notes.list", label="Board").get_json()["result"]["notes"][0]
    assert plain["tasks"] is None and plain["due"] is None and plain["reminder_at"] is None


def test_reminders_follow_the_feature(client, user_h, board):
    allow(client, user_h)
    note = call(client, user_h, "notes.create", title="Card", reminder_at="2027-01-04T09:00:00+08:00")
    note = note.get_json()["result"]["note"]
    assert note["reminder_at"].startswith("2027-01-04T01:00:00")
    r = call(client, user_h, "notes.update", id=note["id"], reminder_at=None).get_json()["result"]["note"]
    assert r["reminder_at"] is None
    assert call(client, user_h, "notes.update", id=note["id"], reminder_at="soon").status_code == 400
    assert call(client, user_h, "notes.update", id=note["id"], reminder_at=5).status_code == 400
    call(client, user_h, "notes.update", id=note["id"], reminder_at="2027-01-04T01:00:00Z")
    # Of one that repeats a module moves the next time, or ends it.
    rule = "FREQ=DAILY;DTSTART=20270104T010000;TZID=UTC"

    def after(at, method="notes.update", **which):
        client.put(f"/api/notes/{note['id']}", headers=user_h, json={"reminder_at": "2027-01-04T01:00:00Z", "reminder_repeat": rule})
        assert call(client, user_h, method, **(which or {"id": note["id"]}), reminder_at=at).status_code == 200
        d = client.get(f"/api/notes/{note['id']}", headers=user_h).get_json()
        return d["reminder_at"], d["reminder_repeat"]
    assert after("2027-01-04T05:00:00Z") == ("2027-01-04T05:00:00Z", rule)
    assert after("2027-01-05T01:00:00Z", "notes.updateMany", ids=[note["id"]]) == ("2027-01-05T01:00:00Z", rule)
    assert after(None) == (None, None)
    call(client, user_h, "notes.update", id=note["id"], reminder_at="2027-01-04T01:00:00Z")
    client.put("/api/modules/reminders", headers=user_h, json={"enabled": False})
    assert call(client, user_h, "notes.get", id=note["id"]).get_json()["result"]["note"]["reminder_at"] is None
    r = call(client, user_h, "notes.update", id=note["id"], reminder_at=None)
    assert r.status_code == 403 and r.get_json()["code"] == "reminders_off"
    # Other changes still work, and leave the hidden reminder alone.
    assert call(client, user_h, "notes.update", id=note["id"], color="amber").status_code == 200
    assert client.get(f"/api/notes/{note['id']}", headers=user_h).get_json()["reminder_at"] is not None


def test_view_only_notes_can_be_organised(client, user_h, admin_h, board):
    allow(client, user_h)
    n = make(client, admin_h, title="Theirs", content="Text", tags=["Owner"])
    r = client.post(f"/api/notes/{n['id']}/collaborators", headers=admin_h,
                    json={"username": "alice", "permission": "view"})
    assert r.status_code in (200, 201)
    got = call(client, user_h, "notes.get", id=n["id"]).get_json()["result"]["note"]
    assert got["permission"] == "view" and got["tags"] == []
    r = call(client, user_h, "notes.update", id=n["id"], tags=["Board/Doing"], updated_at=got["updated_at"])
    assert r.status_code == 200 and r.get_json()["result"]["note"]["tags"] == ["Board/Doing"]
    r = call(client, user_h, "notes.update", id=n["id"], tags=["Board/Done"], title="Mine")
    assert r.status_code == 403 and r.get_json()["code"] == "read_only"
    owner = client.get(f"/api/notes/{n['id']}", headers=admin_h).get_json()
    assert owner["tags"] == ["Owner"] and owner["title"] == "Theirs" and owner["updated_at"] == n["updated_at"]
    r = call(client, user_h, "notes.updateMany", ids=[n["id"]], add_labels=["Board/Done"], remove_labels=["board/doing"])
    assert r.get_json()["result"]["notes"][0]["tags"] == ["Board/Done"]
    assert client.get(f"/api/notes/{n['id']}", headers=admin_h).get_json()["tags"] == ["Owner"]


def test_update_many(client, app, user_h, admin_h, board):
    allow(client, user_h)
    a = make(client, user_h, title="A", tags=["Board/Done", "Home"])
    b = make(client, user_h, title="B", tags=["Board/Done"])
    locked = make(client, user_h, title="L", tags=["Board/Done"], locked=True)
    theirs = make(client, admin_h, title="Not mine")
    ids = [a["id"], b["id"], b["id"], locked["id"], theirs["id"], "nope"]
    r = call(client, user_h, "notes.updateMany", ids=ids, archived=True, remove_labels=["BOARD/done"], add_labels=["Old"])
    assert r.status_code == 200, r.get_json()
    out = r.get_json()["result"]
    assert [(n["title"], n["tags"], n["archived"]) for n in out["notes"]] == \
        [("A", ["Home", "Old"], True), ("B", ["Old"], True)]
    assert {f["id"]: f["code"] for f in out["failed"]} == \
        {locked["id"]: "locked", theirs["id"]: "not_found", "nope": "not_found"}
    assert client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["updated_at"] > a["updated_at"]
    assert client.get(f"/api/notes/{theirs['id']}", headers=admin_h).get_json()["archived"] is False
    with app.app_context():
        row = ModuleAudit.query.filter_by(method="notes.updateMany").order_by(ModuleAudit.id.desc()).first()
        assert row.count == 2 and row.kind == "write" and row.outcome == "ok"
    for bad in ({"ids": []}, {"ids": ["x"] * 201, "archived": True}, {"ids": [a["id"]]}, {"ids": "x", "archived": True},
                {"ids": [a["id"]], "content": "no"}, {"ids": [a["id"]], "tags": []}, {"ids": [a["id"]], "add_labels": "x"}):
        assert call(client, user_h, "notes.updateMany", **bad).status_code == 400, bad


def test_rename_label(client, user_h, board):
    allow(client, user_h)
    a = make(client, user_h, title="A", tags=["Board/Doing", "x"])
    make(client, user_h, title="B", tags=["board/doing/deep"], archived=True)
    r = call(client, user_h, "labels.rename", **{"from": "Board/Doing", "to": "Board/In progress"})
    assert r.status_code == 200 and r.get_json()["result"] == {"changed": 2}
    assert client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["tags"] == ["Board/In progress", "x"]
    assert call(client, user_h, "labels.rename", **{"from": "x", "to": " "}).status_code == 400
    assert call(client, user_h, "labels.rename", **{"to": "y"}).status_code == 400


def test_picture():
    from app.modules.custom.rpc import cover

    md = "# Trip\n![pic](https://x.test/a.png \"t\")\n![](https://x.test/b.png)"
    own = "https://api.test/uploads/12345678-1234-1234-1234-123456789012"
    assert cover(md) == "https://x.test/a.png"
    assert cover(f"![🎤 Voice]({own}.webm)\n![]({own}.jpg)") == own + ".jpg?w=320"
    assert cover(f"![]({own}.gif)") == own + ".gif" and cover("![](data:image/png;base64,AAAA)") is None
    assert cover("no picture") is None


def test_due_skips_days_that_do_not_exist(client, user_h, board):
    allow(client, user_h)
    make(client, user_h, title="Bills", tags=["Board/To do"],
         content="- [ ] pay 📅 2026-13-01\n- [ ] ask 📅 2026-06-31\n- [ ] go due:2026-07-02")
    make(client, user_h, title="Odd", tags=["Board/To do"], content="- [ ] pay 📅 2026-31-12")
    notes = call(client, user_h, "notes.list", label="Board", nested=True).get_json()["result"]["notes"]
    assert {n["title"]: n["due"] for n in notes} == {"Bills": "2026-07-02", "Odd": None}


def test_odd_text_does_not_hold_up_the_server(app):
    """Patterns that look ahead without an end take minutes for these."""
    from app import tasks
    from app.modules.custom.rpc import cover
    from app.services.plain import plain_snippet

    n = 100_000
    texts = ["[" * n, "![" * n, "[[" * n, " " * n + "x", "- [ ] a" + " " * n + "b", "![x](https://e.com/" + "a" * n, "|" * n, "*" * n + "x",
             "[a](" * n, "- [ ] " + "due: " * n, "[a](" + "(" * n, "[a](" + "(b)" * n, "![a](" + "(b)" * n, "![a](" + "(" * n, "![a](x (" * n]
    start = time.perf_counter()
    with app.test_request_context():
        for t in texts:
            plain_snippet(t), cover(t), tasks.tasks_in(t), tasks.counts(t)
    assert time.perf_counter() - start < 5
    assert cover('![A](https://e.com/a.png "t") ') == "https://e.com/a.png" and cover("![A]( <https://e.com/a.png> )") == "https://e.com/a.png"
    assert cover('![Beach](https://e.com/a.png "Beach (2024)")') == "https://e.com/a.png"
    assert cover("![map](https://e.com/Map_(old).png) hi") == "https://e.com/Map_(old).png"
    assert tasks.parse_due("Call Tom   📅 2026-07-02 now") == ("2026-07-02", "Call Tom now")
