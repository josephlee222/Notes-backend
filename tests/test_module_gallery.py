"""What people share in a custom module for others to take a copy of (app/modules/custom/gallery.py)."""
import json
import zipfile
from datetime import timedelta
from io import BytesIO

import pytest

from app.extensions import db
from app.models import ModuleAudit, ModuleGalleryItem, ModuleGalleryReport, User, utcnow
from app.modules.custom import gallery, rpc

from .conftest import login
from .test_custom_modules import app, install, manifest, package  # noqa: F401
from .test_module_rpc import allow, call

MAKER = {"id": "maker", "name": "Maker", "name_localized": {"ja": "メーカー"}, "slots": [{"type": "page"}]}
WATER = {"kind": "module", "title": "Water", "description": "How much you drank", "languages": ["en", "ja"],
         "title_localized": {"ja": "水"}, "description_localized": {"ja": "飲んだ量"},
         "card": {"icon": "M0 0h1", "tags": ["page"]}, "content": {"json": {"name": "Water"}}}
ADMIN = "/api/admin/module-gallery"


@pytest.fixture(autouse=True)
def _limits():
    rpc.reset_limits()
    yield
    rpc.reset_limits()


@pytest.fixture
def bob_h(client):
    assert client.post("/api/auth/register", json={"username": "bob", "password": "secret1"}).status_code == 201
    return login(client, "bob", "secret1")


def setup(client, admin_h, mid, people, **kw):
    m = manifest(**{**MAKER, "id": mid, "permissions": ["gallery"], **kw})
    assert install(client, admin_h, package(m)).status_code == 201
    client.put(f"/api/admin/modules/{mid}", headers=admin_h, json={"policy": "default_on"})
    for h in people:
        allow(client, h, mid)


@pytest.fixture
def maker(client, admin_h, user_h, bob_h):
    setup(client, admin_h, "maker", (admin_h, user_h, bob_h))


def share(client, h, mid="maker", **over):
    return client.post(f"/api/ext/{mid}/gallery", headers=h, json={**WATER, **over})


def shared(client, h, **over):
    r = share(client, h, **over)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["result"]["shared"]["id"]


def report(client, h, item, mid="maker", **body):
    return client.post(f"/api/ext/{mid}/gallery/{item}/report", headers=h, json=body)


def ask(client, h, method, mid="maker", **params):
    r = call(client, h, f"gallery.{method}", mid, **params)
    return r.get_json()["result"] if r.status_code == 200 else (r.status_code, r.get_json()["code"])


def titles(client, h, **params):
    return [i["title"] for i in ask(client, h, "list", **params)["items"]]


def test_share_look_take_and_remove(app, client, user_h, bob_h, maker):  # noqa: F811
    client.put("/api/auth/me", headers=user_h, json={"display_name": "Alice A."})
    r = share(client, user_h)
    assert r.status_code == 200 and r.get_json()["result"]["shared"]["revision"] == 1
    item = r.get_json()["result"]["shared"]["id"]

    seen = ask(client, bob_h, "list")
    assert seen["total"] == 1 and "content" not in seen["items"][0]
    got = ask(client, bob_h, "get", id=item)["item"]
    assert got.pop("content") == WATER["content"] and got == seen["items"][0]
    assert {k: got[k] for k in WATER if k != "content"} == {k: v for k, v in WATER.items() if k != "content"}
    assert (got["author"], got["mine"], got["takes"], got["revision"], got["made_with"]) == ("Alice A.", False, 0, 1, "1.0.0")
    assert got["size"] == len('{"icon":"M0 0h1","tags":["page"]}{"json":{"name":"Water"}}') and "hidden" not in got
    assert ask(client, user_h, "get", id=item)["item"]["mine"] is True

    # Taking counts, apart from one's own. Looking doesn't.
    assert ask(client, bob_h, "take", id=item) == {"takes": 1} and ask(client, user_h, "take", id=item) == {"takes": 1}
    assert ask(client, bob_h, "remove", id=item) == (403, "not_yours")
    assert ask(client, user_h, "remove", id=item) == {"removed": True}
    for method in ("get", "take", "remove"):
        assert ask(client, bob_h, method, id=item) == (404, "gone")
    assert ask(client, bob_h, "list") == {"items": [], "total": 0}
    with app.app_context():
        done = [(a.method, a.kind, a.outcome, a.count, a.note_id) for a in ModuleAudit.query.order_by(ModuleAudit.id)]
    assert done[:5] == [("gallery.share", "store", "ok", 1, None), ("gallery.list", "read", "ok", 1, None),
                        ("gallery.get", "read", "ok", 1, None), ("gallery.get", "read", "ok", 1, None),
                        ("gallery.take", "store", "ok", 1, None)]


def test_shared_again(app, client, admin_h, user_h, bob_h, maker):  # noqa: F811
    item = shared(client, user_h)
    ask(client, bob_h, "take", id=item)
    report(client, bob_h, item, reason="Spam")
    client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": True})
    install(client, admin_h, package(manifest(**MAKER, version="1.1.0", permissions=["gallery"])))
    r = share(client, user_h, id=item, title="Water 2", title_localized=None, languages=["en"], content={"z": "abc"})
    assert r.get_json()["result"]["shared"] == {"id": item, "revision": 2, "hidden": True}
    now = ask(client, user_h, "get", id=item)["item"]
    assert (now["title"], now["languages"], now["content"], now["made_with"]) == ("Water 2", ["en"], {"z": "abc"}, "1.1.0")
    assert "title_localized" not in now and now["description_localized"] == {"ja": "飲んだ量"}
    assert (now["takes"], now["hidden"]) == (1, True) and now["updated_at"] > now["created_at"]
    with app.app_context():
        assert ModuleGalleryItem.query.count() == 1 and ModuleGalleryReport.query.count() == 1
    assert share(client, bob_h, id=item).get_json()["code"] == "gone"  # (it is hidden)
    client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": False})
    assert share(client, bob_h, id=item).status_code == 403
    assert share(client, user_h, id="nope").status_code == 404


def test_the_same_key_is_never_there_twice(client, admin_h, user_h, bob_h, maker):
    first = shared(client, user_h, key="module-abc")
    client.post(f"/api/ext/maker/gallery/{first}/report", headers=bob_h, json={})
    # (The answer got lost, or another page was open: the module doesn't know that it is there.)
    r = share(client, user_h, key="module-abc", title="Water for all")
    assert r.get_json()["result"]["shared"] == {"id": first, "revision": 2}
    assert titles(client, user_h) == ["Water for all"]
    others = {shared(client, user_h, key="part-abc"), shared(client, bob_h, key="module-abc"), shared(client, user_h)}
    assert len(others | {first}) == 4
    # What was shared before there were keys stays what it is, as long as its id comes along.
    old = shared(client, user_h)
    assert shared(client, user_h, id=old, key="module-old") == old
    # And once it isn't shared any more, it begins anew.
    assert ask(client, user_h, "remove", id=first) == {"removed": True}
    assert share(client, user_h, id=first, key="module-abc").get_json()["code"] == "gone"
    r = share(client, user_h, key="module-abc")
    assert r.get_json()["result"]["shared"]["revision"] == 1
    assert ask(client, bob_h, "get", id=r.get_json()["result"]["shared"]["id"])["item"]["takes"] == 0


def test_hidden_also_once_it_was_taken_out(app, client, admin_h, user_h, bob_h, maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(gallery, "MAX_ITEMS", 1)
    item = shared(client, user_h, key="module-abc")
    report(client, bob_h, item, reason="Spam")
    client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": True})
    assert ask(client, user_h, "remove", id=item) == {"removed": True}

    # For its author it is gone, with all that was in it. Admins still see what it was, and why it was reported.
    assert titles(client, user_h, mine=True) == []
    for h in (user_h, admin_h, bob_h):
        assert ask(client, h, "get", id=item) == ask(client, h, "remove", id=item) == (404, "gone")
    assert "modules/maker.gallery.json" not in zipfile.ZipFile(BytesIO(client.get("/api/export", headers=user_h).data)).namelist()
    with app.app_context():
        row = db.session.get(ModuleGalleryItem, item)
        assert (row.card_json, row.content_json, row.size) == ("{}", "null", 0)
    listed = client.get(f"{ADMIN}?reported=1&hidden=1", headers=admin_h).get_json()["items"]
    assert [(i["title"], i["report_count"]) for i in listed] == [("Water", 1)]

    # It takes up none of the person's room, and shared again it is the same one.
    other = shared(client, user_h)
    assert share(client, user_h, key="module-abc").get_json()["code"] == "gallery_full"
    ask(client, user_h, "remove", id=other)
    again = share(client, user_h, key="module-abc").get_json()["result"]["shared"]
    assert again == {"id": item, "revision": 2, "hidden": True}
    assert titles(client, bob_h) == [] and ask(client, user_h, "get", id=item)["item"]["content"] == WATER["content"]

    # Shown again by an admin there is nothing to see as long as it isn't shared.
    ask(client, user_h, "remove", id=item)
    client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": False})
    assert titles(client, bob_h) == []
    assert share(client, user_h, key="module-abc").get_json()["result"]["shared"] == {"id": item, "revision": 3}
    assert titles(client, bob_h) == ["Water"]


def test_search_kinds_and_order(app, client, user_h, bob_h, maker):  # noqa: F811
    water = shared(client, user_h)
    pots = shared(client, bob_h, title="Expense pots", kind="part", title_localized={}, description="100% of_it",
                  description_localized={"fr": "Éparpillé à 9h"})
    old = shared(client, user_h, title="Ａncient", title_localized={"zh-Hans": "古老"}, description="", description_localized={})
    assert titles(client, bob_h, kind="part") == ["Expense pots"] and titles(client, bob_h, mine=True) == ["Expense pots"]
    for words, found in (("water", ["Water"]), ("DRANK wat", ["Water"]), ("飲ん", ["Water"]), ("水　飲", ["Water"]), ("water pots", []),
                         ("古老", ["Ａncient"]), ("ancient", ["Ａncient"]), ("éparpillé", ["Expense pots"]), ("９H", ["Expense pots"]),
                         ("100%", ["Expense pots"]), ("f_i", ["Expense pots"]), ("%", ["Expense pots"]), ("/", []), ("module", [])):
        assert titles(client, bob_h, query=words) == found, words
    with app.app_context():
        for item, days in ((water, 2), (pots, 1), (old, 3)):
            db.session.get(ModuleGalleryItem, item).updated_at = utcnow() - timedelta(days=days)
        db.session.commit()
    assert titles(client, bob_h) == titles(client, bob_h, sort="new") == ["Expense pots", "Water", "Ａncient"]
    ask(client, bob_h, "take", id=old)
    assert titles(client, bob_h) == ["Ａncient", "Expense pots", "Water"]
    assert titles(client, bob_h, sort="new")[0] == "Expense pots"


def test_everything_is_on_one_page(app, client, user_h, maker):  # noqa: F811
    with app.app_context():  # shared in the same moment: only the id tells them apart
        me, now = User.query.filter_by(username="alice").one().id, utcnow()
        db.session.add_all(ModuleGalleryItem(module_id="maker", author_id=me, kind="module", title=f"T{i}", size=2, made_with="1",
                                             content_json="{}", created_at=now, updated_at=now) for i in range(65))
        db.session.commit()
    assert len(titles(client, user_h)) == 24
    for sort in ("popular", "new"):
        seen = [t for offset in (0, 30, 60) for t in titles(client, user_h, sort=sort, limit=30, offset=offset)]
        assert len(seen) == len(set(seen)) == 65
    assert ask(client, user_h, "list", offset=90) == {"items": [], "total": 65}


def test_a_module_sees_only_its_own(client, admin_h, user_h, bob_h, maker):
    setup(client, admin_h, "other", (user_h,), name="Other")
    item = shared(client, bob_h)
    assert ask(client, user_h, "list", "other")["total"] == 0
    for method in ("get", "take", "remove"):
        assert ask(client, user_h, method, "other", id=item) == (404, "gone")
    assert report(client, user_h, item, "other").status_code == 404 and share(client, user_h, "other", id=item).status_code == 404


def test_only_the_apps_windows_share_and_report(client, admin_h, user_h, maker):
    for method in ("share", "report"):
        assert ask(client, user_h, method, **WATER) == (404, "unknown_method")
    setup(client, admin_h, "plain", (user_h,), permissions=["storage"])
    setup(client, admin_h, "later", (), permissions=[], optionalPermissions=["gallery"])
    for mid, why in (("plain", "not_declared"), ("later", "consent_needed")):
        assert ask(client, user_h, "list", mid) == (403, why) and share(client, user_h, mid).get_json()["code"] == why
        assert report(client, user_h, "x", mid).get_json()["code"] == why
    client.post("/api/modules/later/consent", headers=user_h, json={"allow": True, "optional": ["gallery"]})
    assert ask(client, user_h, "list", "later")["total"] == 0
    client.put("/api/modules/maker", headers=user_h, json={"enabled": False})
    assert share(client, user_h).get_json()["code"] == "module_disabled"
    assert share(client, None).status_code == 401


@pytest.mark.parametrize("body", [
    {"title": "  "}, {"title": None}, {"title": 5}, {"title": "x" * 81}, {"title_localized": {"ja": "x" * 81}},
    {"title_localized": ["ja"]}, {"title_localized": {"not a language": "x"}}, {"description": "x" * 501},
    {"description_localized": {"ja": 5}}, {"kind": None}, {"kind": "My kind"}, {"kind": "x" * 21}, {"languages": "en"},
    {"languages": ["e"]}, {"card": "icon"}, {"content": None}, {"id": 5}, {"id": ""},
    {"key": 5}, {"key": ""}, {"key": "a b"}, {"key": "x" * 65}])
def test_refused(client, user_h, maker, body):
    r = share(client, user_h, **body)
    assert r.status_code == 400 and r.get_json()["error"], r.get_json()


def test_odd_but_fine(client, user_h, maker):
    """What doesn't have to be there, and texts that aren't as tidy as they could be."""
    body = {"kind": "part", "title": " Stars\n and\0 more ", "title_localized": {"ja": " ", "fr": " Étoiles "}, "content": [1, "\0"]}
    r = client.post("/api/ext/maker/gallery", headers=user_h, json=body)
    got = ask(client, user_h, "get", id=r.get_json()["result"]["shared"]["id"])["item"]
    assert (got["title"], got["title_localized"], got["description"]) == ("Stars and more", {"fr": "Étoiles"}, "")
    assert (got["languages"], got["card"], got["content"]) == ([], {}, [1, "\0"])
    deep = '{"kind":"x","title":"Deep","content":' + "[" * 900 + "]" * 900 + "}"
    r = client.post("/api/ext/maker/gallery", headers={**user_h, "Content-Type": "application/json"}, data=deep)
    assert ask(client, user_h, "get", id=r.get_json()["result"]["shared"]["id"])["item"]["content"]
    for params in ({"sort": "old"}, {"limit": 61}, {"limit": "5"}, {"offset": -1}, {"mine": 1}, {"query": "x" * 101}, {"kind": 5}):
        assert call(client, user_h, "gallery.list", "maker", **params).status_code == 400, params
    assert call(client, user_h, "gallery.get", "maker").status_code == 400


def test_limits(app, client, user_h, bob_h, maker, monkeypatch):  # noqa: F811
    r = share(client, user_h, content={"z": "x" * 300 * 1024})
    assert r.status_code == 413 and r.get_json()["code"] == "too_big" and "300 KB" in r.get_json()["error"]
    assert share(client, user_h, content={"z": "水" * 100 * 1024}).status_code == 413  # bytes, not letters
    assert share(client, user_h, card={"icon": "M" * 6 * 1024}).get_json()["code"] == "too_big"
    item = shared(client, user_h, content={"z": "x" * 299 * 1024})

    # All of it together: what takes the place of something may be as large as that was.
    monkeypatch.setitem(app.config, "MODULE_GALLERY_MB", 0.5)
    full = share(client, bob_h, content={"z": "x" * 299 * 1024})
    assert full.status_code == 409 and full.get_json()["code"] == "gallery_full"
    assert share(client, user_h, id=item, content={"z": "y" * 299 * 1024}).status_code == 200
    monkeypatch.setattr(gallery, "MAX_ITEMS", 2)
    shared(client, user_h)
    full = share(client, user_h)
    assert full.status_code == 409 and full.get_json()["code"] == "gallery_full" and "Stop sharing one" in full.get_json()["error"]
    assert share(client, user_h, id=item).status_code == 200 and share(client, bob_h).status_code == 200

    # So many times a day (four so far), each person for themselves.
    monkeypatch.setattr(gallery, "SHARES_A_DAY", 5)
    shared(client, user_h, id=item)
    r = share(client, user_h, id=item)
    assert r.status_code == 429 and r.get_json()["code"] == "rate_limited" and share(client, bob_h).status_code == 200
    with app.app_context():
        assert ModuleAudit.query.order_by(ModuleAudit.id.desc()).filter_by(outcome="limited").first().method == "gallery.share"
        ModuleAudit.query.update({"created_at": utcnow() - timedelta(hours=25)})
        db.session.commit()
    assert share(client, user_h, id=item).status_code == 200


def test_the_limit_holds_for_many_at_once(app, client, user_h, maker, monkeypatch):  # noqa: F811
    """What was shared counts from the moment it is there, not only once the call is written down after it."""
    monkeypatch.setattr(gallery, "SHARES_A_DAY", 2)
    shared(client, user_h)
    with app.app_context():
        assert ModuleAudit.query.filter_by(method="gallery.share", outcome="ok", kind="store", count=1).count() == 1  # (once)
    monkeypatch.setattr(rpc, "_audit", lambda *_: None)
    shared(client, user_h)
    assert share(client, user_h).status_code == 429


def test_deleted_at_the_same_moment(client, admin_h, user_h, bob_h, maker, at_once):
    gone = "DELETE FROM module_gallery"
    item = shared(client, user_h)
    with at_once(gallery, "_find", gone) as came:  # it was read whole
        assert ask(client, bob_h, "get", id=item)["item"]["content"] == WATER["content"] and came == ["done"]
    item = shared(client, user_h)
    with at_once(gallery, "_for_admin", gone) as came:  # who deletes it waits until it is hidden
        r = client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": True, "clear_reports": True})
        assert r.status_code == 200 and came == ["waits"]
    with at_once(db.session, "commit", f"{gone} WHERE hidden"):
        r = client.patch(f"{ADMIN}/{item}", headers=admin_h, json={"hidden": True})
        assert r.status_code == 200 and r.get_json()["hidden"] is True and r.get_json()["title"] == "Water"
    with at_once(db.session, "commit", gone):
        r = share(client, user_h)
        assert r.status_code == 200 and r.get_json()["result"]["shared"]["revision"] == 1
    assert ask(client, bob_h, "list")["total"] == 0


def test_reports_and_what_an_admin_does(client, admin_h, user_h, bob_h, maker):
    bad, good = shared(client, user_h, title="Bad"), shared(client, user_h, title="Good")

    def listed(query=""):
        r = client.get(f"{ADMIN}{query}", headers=admin_h).get_json()
        assert r["total"] == len(r["items"])
        return [i["title"] for i in r["items"]]

    assert listed("?reported=1") == []
    assert report(client, bob_h, bad, reason="Spam or advertising\nbuy this").get_json() == {"result": {"reported": True}}
    report(client, bob_h, bad, reason="Something else\nworse")
    report(client, bob_h, bad)  # said again without a word: what was said stays
    report(client, admin_h, bad)
    assert listed("?reported=1&hidden=0") == ["Bad"] and listed() == ["Good", "Bad"] and listed("?q=goo") == ["Good"]
    it = client.get(f"{ADMIN}?reported=1", headers=admin_h).get_json()["items"][0]
    assert it["report_count"] == 2 and {r["reason"] for r in it["reports"]} == {"Something else\nworse", ""}
    assert it["module"] == {"id": "maker", "name": "Maker", "name_localized": {"ja": "メーカー"}}
    assert it["author"] == "alice" and it["hidden"] is False and "content" not in it

    # Hidden: only its author and admins still see it, and nobody finds it in the list.
    r = client.patch(f"{ADMIN}/{bad}", headers=admin_h, json={"hidden": True})
    assert r.status_code == 200 and r.get_json()["hidden"] is True and r.get_json()["report_count"] == 2
    assert listed("?reported=1&hidden=0") == [] and listed("?hidden=1") == ["Bad"]
    for h in (bob_h, admin_h, user_h):
        assert titles(client, h) == ["Good"]
    assert ask(client, bob_h, "get", id=bad) == ask(client, bob_h, "take", id=bad) == (404, "gone")
    assert report(client, bob_h, bad).status_code == 404
    assert ask(client, admin_h, "get", id=bad)["item"]["hidden"] is True
    mine = ask(client, user_h, "list", mine=True)
    assert mine["total"] == 2 and {i["title"]: i.get("hidden") for i in mine["items"]} == {"Bad": True, "Good": None}

    # Shown again, with its reports dealt with; it can be reported once more.
    r = client.patch(f"{ADMIN}/{bad}", headers=admin_h, json={"hidden": False, "clear_reports": True}).get_json()
    assert r["hidden"] is False and r["reports"] == [] and len(titles(client, bob_h)) == 2
    report(client, bob_h, bad, reason="Spam")
    assert listed("?reported=1") == ["Bad"]
    assert client.delete(f"{ADMIN}/{bad}", headers=admin_h).status_code == 200 and listed() == ["Good"]
    assert client.delete(f"{ADMIN}/{bad}", headers=admin_h).get_json()["code"] == "gone"
    assert client.patch(f"{ADMIN}/{bad}", headers=admin_h, json={}).status_code == 404
    assert client.patch(f"{ADMIN}/{good}", headers=admin_h, json={"hidden": "yes"}).status_code == 400
    for r in (client.get(ADMIN, headers=user_h), client.patch(f"{ADMIN}/{good}", headers=user_h, json={"hidden": True}),
              client.delete(f"{ADMIN}/{good}", headers=user_h)):
        assert r.status_code == 403


def test_gone_with_its_author_or_with_the_module(app, client, admin_h, user_h, bob_h, maker):  # noqa: F811
    setup(client, admin_h, "other", (bob_h,), name="Other")
    shared(client, user_h)
    item = shared(client, bob_h, title="Bob's")
    kept = shared(client, bob_h, mid="other")
    report(client, user_h, item)
    # Off keeps it.
    client.put("/api/admin/modules/maker", headers=admin_h, json={"policy": "off"})
    client.put("/api/admin/modules/maker", headers=admin_h, json={"policy": "default_on"})
    assert ask(client, bob_h, "list")["total"] == 2
    assert client.delete("/api/auth/me", headers=user_h, json={"password": "secret1"}).status_code == 200
    assert titles(client, bob_h) == ["Bob's"]
    with app.app_context():
        assert ModuleGalleryReport.query.count() == 0
    report(client, admin_h, item)
    assert client.delete("/api/admin/modules/packages/maker", headers=admin_h).status_code == 200
    with app.app_context():
        assert [i.id for i in ModuleGalleryItem.query] == [kept] and ModuleGalleryReport.query.count() == 0


def test_in_the_export(client, user_h, bob_h, maker):
    shared(client, user_h)
    shared(client, bob_h, title="Bob's")
    zf = zipfile.ZipFile(BytesIO(client.get("/api/export", headers=user_h).data))
    mine = json.loads(zf.read("modules/maker.gallery.json"))
    assert [(i["title"], i["title_localized"], i["content"]) for i in mine] == [("Water", {"ja": "水"}, WATER["content"])]
