"""Custom modules calling the server for the signed-in person (app/modules/custom/rpc.py): consent, permissions,
the note methods, limits and the audit."""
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
    r = client.post(f"/api/modules/{mid}/consent", headers=h, json={"allow": on})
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
    install(client, admin_h, package(manifest(permissions=PERMS)))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    assert me_module(client, user_h, "kanban")["custom"]["granted"] == []


def test_module_files_allow_any_origin(client, board):
    r = client.get("/kanban/1.0.0/app.js", headers=HOST)
    assert r.headers["Access-Control-Allow-Origin"] == "*"
