"""Pictures that custom modules add to a person's files (POST /api/ext/<id>/uploads in app/modules/custom/rpc.py)."""
import io
import os
from datetime import timedelta

import pytest
from PIL import Image as Picture

from app import file_uses
from app.extensions import db
from app.models import Image, ModuleAudit, User, utcnow
from app.modules.custom import rpc
from app.services import notes as svc

from .test_custom_modules import app, install, manifest, package  # noqa: F401
from .test_module_rpc import allow, call


@pytest.fixture(autouse=True)
def _limits():
    rpc.reset_limits()


@pytest.fixture
def photos(client, admin_h, user_h):
    install(client, admin_h, package(manifest(permissions=["storage", "uploads"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h)
    return "kanban"


def png(size=(40, 30)):
    buf = io.BytesIO()
    Picture.new("RGB", size, "teal").save(buf, "PNG")
    return buf.getvalue()


def add(client, h, data=None, name="holiday.png", field="file"):
    return client.post("/api/ext/kanban/uploads", headers=h, data={field: (io.BytesIO(data or png()), name)})


def test_adds_a_picture_to_the_persons_files(client, user_h, photos):
    r = add(client, user_h)
    assert r.status_code == 200
    made = r.get_json()["result"]
    assert (made["width"], made["height"], made["mime_type"]) == (40, 30, "image/png")
    assert set(made) == {"id", "url", "width", "height", "size", "mime_type"}
    assert client.get("/uploads/" + made["url"].rsplit("/", 1)[1]).data == png()
    assert [i["original_name"] for i in client.get("/api/uploads", headers=user_h).get_json()["images"]] == ["holiday.png"]


def test_only_pictures(client, user_h, photos):
    for data, name in ((b"%PDF-1.7 x", "a.pdf"), (b"OggS" + bytes(60), "a.png"), (b"hello", "a.png"),
                       (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "a.svg")):
        r = add(client, user_h, data, name)
        assert (r.status_code, r.get_json()["code"]) == (415, "not_a_picture"), name
    assert add(client, user_h, field="picture").status_code == 400
    assert client.get("/api/uploads", headers=user_h).get_json()["images"] == []


def test_needs_the_permission(client, admin_h, user_h):
    assert add(client, user_h).status_code == 404  # no such module
    install(client, admin_h, package(manifest(permissions=["storage"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h)
    assert add(client, user_h).get_json()["code"] == "not_declared"
    install(client, admin_h, package(manifest(version="1.1.0", permissions=["storage", "uploads"])))
    r = add(client, user_h)
    assert (r.status_code, r.get_json()["code"], r.get_json()["permission"]) == (403, "consent_needed", "uploads")
    allow(client, user_h)
    assert add(client, user_h).status_code == 200
    assert client.post("/api/ext/kanban/uploads", data={"file": (io.BytesIO(png()), "a.png")}).status_code == 401


def test_quota_and_limits(app, client, user_h, photos):  # noqa: F811
    with app.app_context():
        User.query.update({"storage_quota": len(png()) + 10})
        db.session.commit()
    assert add(client, user_h).status_code == 200
    r = add(client, user_h)
    assert (r.status_code, r.get_json()["code"]) == (413, "quota_full")
    with app.app_context():
        User.query.update({"storage_quota": None})
        db.session.commit()
    app.config["MODULE_WRITES_PER_MINUTE"] = 2
    rpc.reset_limits()
    assert add(client, user_h).status_code == 200
    assert add(client, user_h).get_json()["code"] == "rate_limited"
    assert call(client, user_h, "storage.set", key="a", value=1).status_code == 200  # what it keeps doesn't count
    with app.app_context():
        rows = [(a.method, a.kind, a.outcome, a.count) for a in ModuleAudit.query.filter_by(method="uploads.add").order_by(ModuleAudit.id)]
    assert rows == [("uploads.add", "upload", "ok", 1), ("uploads.add", "upload", "error", 0),
                    ("uploads.add", "upload", "ok", 1), ("uploads.add", "upload", "limited", 0)]


def test_many_at_once_dont_get_past_the_limits(app, client, user_h, photos, monkeypatch):  # noqa: F811
    # While one is being written, another of the same size is stored.
    write, first = svc.write_upload, []
    me = client.get("/api/auth/me", headers=user_h).get_json()["id"]

    def slowly(stream, path):
        write(stream, path)
        if not first:
            first.append(path)
            db.session.add(Image(id="x", user_id=me, filename="x.png", mime_type="image/png", size=len(png())))
            db.session.commit()

    monkeypatch.setattr(svc, "write_upload", slowly)
    with app.app_context():
        User.query.update({"storage_quota": len(png()) + 10})
        db.session.commit()
    r = add(client, user_h)
    assert (r.status_code, r.get_json()["code"]) == (413, "quota_full")
    assert not os.path.exists(first[0])
    with app.app_context():
        assert [i.id for i in Image.query] == ["x"]
        User.query.update({"storage_quota": None})
        db.session.commit()
    # None of these is written down before the next one comes.
    monkeypatch.setattr(rpc, "_audit", lambda *a, **k: None)
    app.config["MODULE_WRITES_PER_MINUTE"] = 2
    rpc.reset_limits()
    assert [add(client, user_h).status_code for _ in range(3)] == [200, 200, 429]


def test_too_big(app, client, user_h, photos):  # noqa: F811
    app.config["MAX_CONTENT_LENGTH"] = 2 ** 20
    r = add(client, user_h, png() + bytes(2 ** 20))
    assert (r.status_code, r.get_json()["code"], r.get_json()["error"]) == (413, "too_big", "Pictures can be up to 1 MB")
    with app.app_context():
        assert [(a.method, a.outcome) for a in ModuleAudit.query] == [("uploads.add", "error")]


def test_stays_for_as_long_as_the_module_keeps_it(app, client, user_h, photos):  # noqa: F811
    kept, dropped = (add(client, user_h).get_json()["result"] for _ in range(2))
    call(client, user_h, "storage.set", key="b:1", value={"items": {"x": {"url": kept["url"]}}})
    seen = {i["id"]: i for i in client.get("/api/uploads?uses=1", headers=user_h).get_json()["images"]}
    assert seen[kept["id"]]["used_in"] == [{"type": "module", "id": "kanban"}] and seen[dropped["id"]]["used_in"] == []
    with app.app_context():
        now = utcnow()
        for day in range(app.config["UNUSED_FILES_DAYS"] + 2):
            file_uses.clean_up(now + timedelta(days=day))
        assert [i.id for i in Image.query] == [kept["id"]]
        assert os.listdir(app.config["UPLOAD_FOLDER"]).count(kept["url"].rsplit("/", 1)[1]) == 1
