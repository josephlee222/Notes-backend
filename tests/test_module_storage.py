"""What custom modules keep on the server for each person (app/modules/custom/storage.py)."""
import io
import json
import zipfile

import pytest

from app.extensions import db
from app.models import ModuleAudit, ModuleData, User, utcnow
from app.modules.custom import rpc, storage

from .test_custom_modules import app, install, manifest, me_module, package  # noqa: F401
from .test_module_rpc import allow, call


@pytest.fixture(autouse=True)
def _limits():
    rpc.reset_limits()


@pytest.fixture
def store(client, admin_h, user_h):
    install(client, admin_h, package(manifest(permissions=["storage"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h)
    return "kanban"


def ok(client, h, method, **params):
    r = call(client, h, method, **params)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["result"]


def test_set_get_list_delete(client, user_h, store):
    assert ok(client, user_h, "storage.get", key="order") == {"value": None, "updated_at": None}
    value = {"To do": ["a", "b"], "n": 1.5, "é": None}
    out = ok(client, user_h, "storage.set", key="order", value=value)
    assert out["used"] == len("order") + len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    assert out["limit"] == 1024 * 1024
    got = ok(client, user_h, "storage.get", key="order")
    assert got["value"] == value and got["updated_at"] == out["updated_at"]
    ok(client, user_h, "storage.set", key="order", value=[])
    ok(client, user_h, "storage.set", key="view:1", value=False)
    ok(client, user_h, "storage.set", key="view:2", value=None)  # null is a value; the key stays
    listed = ok(client, user_h, "storage.list")
    assert [i["key"] for i in listed["items"]] == ["order", "view:1", "view:2"]
    assert listed["used"] == sum(i["size"] for i in listed["items"])
    assert [i["key"] for i in ok(client, user_h, "storage.list", prefix="view:")["items"]] == ["view:1", "view:2"]
    assert ok(client, user_h, "storage.delete", key="view:1") == {"deleted": True}
    assert ok(client, user_h, "storage.delete", key="view:1") == {"deleted": False}
    assert me_module(client, user_h, "kanban")["custom"]["saved"] == ok(client, user_h, "storage.list")["used"]


def test_first_value_saved_twice_at_once(app, client, user_h, store, monkeypatch):  # noqa: F811
    real, calls = storage.used_bytes, []

    def used_bytes(user_id, module_id):
        used = real(user_id, module_id)
        if not calls:  # the other page's save lands between looking for the key and saving it
            db.session.rollback()
            with db.engine.begin() as other:
                other.execute(db.insert(ModuleData).values(user_id=user_id, module_id=module_id, key="order",
                                                           value_json="1", size=6, updated_at=utcnow()))
        calls.append(1)
        return used

    monkeypatch.setattr(storage, "used_bytes", used_bytes)
    assert ok(client, user_h, "storage.set", key="order", value=2)["used"] == 6
    assert ok(client, user_h, "storage.get", key="order")["value"] == 2 and len(calls) == 2


def test_only_over_what_was_read(client, user_h, store):
    """With updated_at a value isn't written over what another device kept there meanwhile."""
    first = ok(client, user_h, "storage.set", key="b", value=1, updated_at=None)["updated_at"]
    r = call(client, user_h, "storage.set", key="b", value=9, updated_at=None)  # it was read before there was one
    assert r.status_code == 409 and r.get_json()["code"] == "conflict"
    assert r.get_json()["value"] == 1 and r.get_json()["updated_at"] == first
    second = ok(client, user_h, "storage.set", key="b", value=2, updated_at=first)["updated_at"]
    assert second != first
    assert call(client, user_h, "storage.set", key="b", value=9, updated_at=first).get_json()["value"] == 2
    ok(client, user_h, "storage.set", key="b", value=3)  # without it the last write wins, as ever
    ok(client, user_h, "storage.delete", key="b")
    gone = call(client, user_h, "storage.set", key="b", value=9, updated_at=second)
    assert gone.status_code == 409 and gone.get_json()["value"] is None and gone.get_json()["updated_at"] is None
    assert ok(client, user_h, "storage.get", key="b")["value"] is None


def test_two_saves_over_the_same_value_at_once(client, user_h, store, monkeypatch):
    """What is written over is read behind the database's write lock, so a save that lands just before it is seen."""
    start = ok(client, user_h, "storage.set", key="b", value="start")["updated_at"]
    real = storage.write_lock

    def write_lock():
        with db.engine.begin() as other:
            other.execute(db.update(ModuleData).values(value_json='"theirs"', updated_at=utcnow()))
        real()

    monkeypatch.setattr(storage, "write_lock", write_lock)
    r = call(client, user_h, "storage.set", key="b", value="mine", updated_at=start)
    assert r.status_code == 409 and r.get_json()["value"] == "theirs"
    assert ok(client, user_h, "storage.get", key="b")["value"] == "theirs"


def test_bad_requests(client, user_h, store):
    for params in ({}, {"key": ""}, {"key": 5}, {"key": "x" * 129}, {"key": "a\nb"}):
        assert call(client, user_h, "storage.get", **params).status_code == 400, params
    assert call(client, user_h, "storage.set", key="a").status_code == 400  # no value
    ok(client, user_h, "storage.set", key="a", value="half \ud800")  # half a character can't be stored
    assert ok(client, user_h, "storage.get", key="a")["value"] == "half \ufffd"


def test_full(client, user_h, store, app, monkeypatch):
    monkeypatch.setitem(app.config, "MODULE_STORAGE_KB", 1)
    ok(client, user_h, "storage.set", key="a", value="x" * 600)
    r = call(client, user_h, "storage.set", key="b", value="y" * 600)
    assert r.status_code == 413 and r.get_json()["code"] == "storage_full"
    assert r.get_json()["used"] == 603 and r.get_json()["limit"] == 1024
    ok(client, user_h, "storage.set", key="a", value="z" * 1000)  # replacing counts the new size only
    monkeypatch.setattr("app.modules.custom.storage.MAX_KEYS", 1)
    ok(client, user_h, "storage.set", key="a", value="")
    assert call(client, user_h, "storage.set", key="c", value=1).get_json()["code"] == "storage_full"


def test_needs_permission_and_keeps_people_and_modules_apart(client, admin_h, user_h, store):
    install(client, admin_h, package(manifest(id="other", name="Other", permissions=["storage"])))
    client.put("/api/admin/modules/other", headers=admin_h, json={"policy": "default_on"})
    assert call(client, user_h, "storage.get", mid="other", key="a").get_json()["code"] == "consent_needed"
    allow(client, user_h, "other")
    allow(client, admin_h)
    ok(client, user_h, "storage.set", key="a", value="mine")
    assert ok(client, admin_h, "storage.get", key="a")["value"] is None
    r = call(client, user_h, "storage.get", mid="other", key="a")
    assert r.get_json()["result"]["value"] is None


def test_not_counted_as_note_changes(client, user_h, store, app, monkeypatch):
    monkeypatch.setitem(app.config, "MODULE_WRITES_PER_MINUTE", 1)
    for i in range(5):
        ok(client, user_h, "storage.set", key="a", value=i)
    with app.app_context():
        assert {a.kind for a in ModuleAudit.query} == {"store"}


def test_kept_while_off_deleted_by_the_person_or_with_the_module(client, admin_h, user_h, store, app):
    ok(client, user_h, "storage.set", key="a", value="mine")
    allow(client, admin_h)
    ok(client, admin_h, "storage.set", key="a", value="theirs")
    client.put("/api/modules/kanban", headers=user_h, json={"enabled": False})
    entry = me_module(client, user_h, "kanban")
    assert entry["enabled"] is False and entry["custom"]["saved"] == 7
    admin_entry = next(m for m in client.get("/api/admin/modules", headers=admin_h).get_json() if m["id"] == "kanban")
    assert admin_entry["custom"]["saved"] == {"people": 2, "bytes": 7 + 9}

    r = client.delete("/api/modules/kanban/data", headers=user_h)
    assert r.status_code == 200 and next(m for m in r.get_json() if m["id"] == "kanban")["custom"]["saved"] == 0
    assert ok(client, admin_h, "storage.get", key="a")["value"] == "theirs"

    client.delete("/api/admin/modules/packages/kanban", headers=admin_h)
    with app.app_context():
        assert ModuleData.query.count() == 0


def test_in_the_export_and_gone_with_the_account(client, user_h, store, app):
    ok(client, user_h, "storage.set", key="order", value={"Done": ["é"]})
    r = client.get("/api/export", headers=user_h)
    with zipfile.ZipFile(io.BytesIO(r.data)) as z:
        assert json.loads(z.read("modules/kanban.json")) == {"order": {"Done": ["é"]}}
    with app.app_context():
        db.session.delete(User.query.filter_by(username="alice").one())
        db.session.commit()
        assert ModuleData.query.count() == 0
