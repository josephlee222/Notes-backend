"""Feature modules: the admin's policy, each user's choice, and what turning one off refuses (API and MCP)."""
import io
from datetime import date, timedelta

from app.models import utcnow

from .conftest import login
from .test_mcp import call, mcp_client, new_note, pat, rpc  # noqa: F401 (fixture)

# Agenda ranges run to tomorrow, so notes made today (its "recent edits") are inside them whatever the date.
TOMORROW = (date.today() + timedelta(days=1)).isoformat()


def mods(client, h):
    return {m["id"]: m for m in client.get("/api/auth/me", headers=h).get_json()["modules"]}


def test_defaults_and_user_switch(client, user_h):
    m = mods(client, user_h)
    assert set(m) == {"tasks", "calendar", "reminders", "graph", "templates", "marketplace", "notebooks", "comments", "lock",
                      "attachments", "media", "diagrams", "math", "live", "ai"}
    # Everything is on except AI apps, which waits until the person allows it (as "Allow AI apps" did).
    assert all(v["enabled"] == (k != "ai") and not v["locked"] and v["reason"] is None for k, v in m.items())

    r = client.put("/api/modules/graph", headers=user_h, json={"enabled": False})
    assert r.status_code == 200 and {x["id"]: x for x in r.get_json()}["graph"]["enabled"] is False
    assert client.get("/api/graph", headers=user_h).get_json()["code"] == "module_disabled"
    assert client.get("/api/graph", headers=user_h).status_code == 403
    client.put("/api/modules/graph", headers=user_h, json={"enabled": True})
    assert client.get("/api/graph", headers=user_h).status_code == 200

    assert client.put("/api/modules/nope", headers=user_h, json={"enabled": False}).status_code == 404
    assert client.put("/api/modules/graph", headers=user_h, json={"enabled": "no"}).status_code == 400


def test_requires(client, user_h):
    # Templates off takes the marketplace with it, and turning the marketplace on brings templates back.
    client.put("/api/modules/templates", headers=user_h, json={"enabled": False})
    m = mods(client, user_h)
    assert m["marketplace"] == {"id": "marketplace", "enabled": False, "locked": False, "reason": "requires:templates"}
    r = client.get("/api/marketplace", headers=user_h)
    assert r.status_code == 403 and r.get_json()["module"] == "marketplace"
    client.put("/api/modules/marketplace", headers=user_h, json={"enabled": True})
    m = mods(client, user_h)
    assert m["templates"]["enabled"] and m["marketplace"]["enabled"]
    assert client.get("/api/marketplace", headers=user_h).status_code == 200


def test_admin_counts_who_can_use_it(client, admin_h, user_h):
    """A module isn't on for someone who has the one it needs off, whatever they or the admin chose for it."""
    def on():
        rows = {r["id"]: r["users_on"] for r in client.get("/api/admin/modules", headers=admin_h).get_json()}
        return rows["templates"], rows["marketplace"]
    assert on() == (2, 2)
    client.put("/api/modules/templates", headers=user_h, json={"enabled": False})
    assert on() == (1, 1)
    client.put("/api/admin/modules/templates", headers=admin_h, json={"policy": "off"})
    client.put("/api/admin/modules/marketplace", headers=admin_h, json={"policy": "always_on"})
    assert on() == (0, 0)


def test_admin_policy(client, admin_h, user_h):
    assert client.get("/api/admin/modules", headers=user_h).status_code == 403
    client.put("/api/modules/tasks", headers=user_h, json={"enabled": False})
    rows = {r["id"]: r for r in client.get("/api/admin/modules", headers=admin_h).get_json()}
    assert rows["tasks"]["policy"] == "default_on" and rows["tasks"]["users_total"] == 2
    assert rows["tasks"]["users_on"] == 1 and rows["graph"]["users_on"] == 2

    assert client.put("/api/admin/modules/graph", headers=admin_h, json={"policy": "maybe"}).status_code == 400
    client.put("/api/admin/modules/graph", headers=admin_h, json={"policy": "off"})
    assert mods(client, user_h)["graph"] == {"id": "graph", "enabled": False, "locked": True, "reason": "admin_off"}
    assert client.put("/api/modules/graph", headers=user_h, json={"enabled": True}).status_code == 403

    client.put("/api/admin/modules/tasks", headers=admin_h, json={"policy": "always_on"})
    assert mods(client, user_h)["tasks"]["enabled"] is True  # overrides the user's own "off"
    client.put("/api/admin/modules/tasks", headers=admin_h, json={"policy": "default_on"})
    assert mods(client, user_h)["tasks"]["enabled"] is False  # ...which comes back afterwards

    client.put("/api/admin/modules/templates", headers=admin_h, json={"policy": "available"})
    assert mods(client, user_h)["templates"]["enabled"] is False  # available = off until the user turns it on
    client.put("/api/admin/modules/templates", headers=admin_h, json={"policy": "off"})
    r = client.put("/api/modules/marketplace", headers=user_h, json={"enabled": True})
    assert r.status_code == 409 and "Templates" in r.get_json()["error"]


def test_off_keeps_data(client, user_h):
    n = new_note(client, user_h, title="T", content="- [ ] a")
    client.put("/api/modules/tasks", headers=user_h, json={"enabled": False})
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["content"] == "- [ ] a"


def test_mcp_tools_follow_modules(app, client, user_h, mcp_client):  # noqa: F811
    token = pat(client, user_h)
    names = lambda: {t["name"] for t in rpc(mcp_client, token, "tools/list").json()["result"]["tools"]}  # noqa: E731
    everything = names()
    assert {"list_tasks", "graph_overview", "list_templates", "browse_marketplace"} <= everything
    t = new_note(client, user_h, title="Tpl", content="Body", is_template=True)

    client.put("/api/modules/templates", headers=user_h, json={"enabled": False})
    client.put("/api/modules/graph", headers=user_h, json={"enabled": False})
    shown = names()
    assert everything - shown == {"list_templates", "browse_marketplace", "get_marketplace_template",
                                  "install_template", "publish_template", "graph_overview", "note_links"}
    text, err = call(mcp_client, token, "graph_overview")
    assert err and "Settings > Features" in text
    text, err = call(mcp_client, token, "create_note", title="x", template_id=t["id"])
    assert err and "Templates are turned off" in text

    new_note(client, user_h, title="Due", content="- [ ] pay 📅 2026-12-15", reminder_at="2026-12-15T09:00:00Z")
    text, _ = call(mcp_client, token, "agenda", start="2026-12-14", end=TOMORROW)
    assert "Overdue tasks" in text
    client.put("/api/modules/tasks", headers=user_h, json={"enabled": False})
    text, err = call(mcp_client, token, "agenda", start="2026-12-14", end=TOMORROW)
    assert not err and "Due" in text and "Overdue tasks" not in text

    from app.models import McpAudit
    with app.app_context():
        assert McpAudit.query.filter_by(tool="graph_overview", outcome="denied").count() == 1


def test_deleting_a_user_removes_choices(app, client, admin_h, user_h):
    client.put("/api/modules/graph", headers=user_h, json={"enabled": False})
    uid = client.get("/api/auth/me", headers=user_h).get_json()["id"]
    assert client.delete(f"/api/admin/users/{uid}", headers=admin_h).status_code == 200
    from app.models import UserModule
    with app.app_context():
        assert UserModule.query.count() == 0
    login(client, "admin", "adminpass")


def test_every_mcp_tool_is_tagged(client, user_h, mcp_client):  # noqa: F811
    from app.modules import ALL_MODULES, CORE_TOOLS
    token = pat(client, user_h)
    names = {t["name"] for t in rpc(mcp_client, token, "tools/list").json()["result"]["tools"]}
    tagged = {t for m in ALL_MODULES.values() for t in m.tools}
    assert not tagged & CORE_TOOLS
    assert names - tagged - CORE_TOOLS == set()  # a new tool must say which module it belongs to


def test_phase2_modules(app, client, user_h, mcp_client):  # noqa: F811
    off = lambda mid: client.put(f"/api/modules/{mid}", headers=user_h, json={"enabled": False})  # noqa: E731
    n = new_note(client, user_h, title="N", content="x", reminder_at="2026-12-15T09:00:00Z", tags=["Book"])
    token = pat(client, user_h)
    assert client.post("/api/notebooks", headers=user_h, json={"label": "Book"}).status_code in (200, 201)
    assert client.get("/api/public/u/alice").status_code == 200
    text, _ = call(mcp_client, token, "agenda", start="2026-12-14", end=TOMORROW)
    assert "Overdue reminders:" in text

    off("comments")
    r = client.get(f"/api/notes/{n['id']}/comments", headers=user_h)
    assert r.status_code == 403 and r.get_json()["module"] == "comments"
    assert call(mcp_client, token, "add_comment", note_id=n["id"], body="hi")[1]

    off("notebooks")
    assert client.get("/api/notebooks", headers=user_h).status_code == 403
    assert client.get("/api/public/u/alice").status_code == 404  # public pages follow the owner
    assert client.get("/api/public/og/u/alice").status_code == 404

    off("reminders")
    text, err = call(mcp_client, token, "agenda", start="2026-12-14", end=TOMORROW)
    assert not err and "Reminders" not in text and "N" in text
    assert call(mcp_client, token, "set_reminder", note_id=n["id"], reminder_at=None)[1]
    assert client.post("/api/push/subscribe", headers=user_h, json={}).status_code == 403
    from app.push import send_due_reminders
    just_now = (utcnow() - timedelta(minutes=1)).isoformat() + "Z"
    client.patch(f"/api/notes/{n['id']}/mine", headers=user_h, json={"reminder_at": just_now})
    with app.app_context():
        assert send_due_reminders() == 1  # marked sent (skipped, not saved up for later)

    off("calendar")
    assert call(mcp_client, token, "agenda")[1]
    assert client.get("/api/calendar", headers=user_h).status_code == 403
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).status_code == 200  # data stays


def test_content_modules_refuse_uploads(client, user_h):
    off = lambda mid: client.put(f"/api/modules/{mid}", headers=user_h, json={"enabled": False})  # noqa: E731
    up = lambda body, name, q="": client.post(f"/api/uploads{q}", headers=user_h,  # noqa: E731
                                              data={"file": (io.BytesIO(body), name)})
    pdf, ogg = b"%PDF-1.4\n" + b"0" * 40, b"OggS" + b"\0" * 40
    off("attachments")
    r = up(pdf, "a.pdf", "?kind=file")
    assert r.status_code == 403 and r.get_json()["module"] == "attachments"
    assert up(ogg, "v.ogg").status_code == 201  # voice notes are the media module's
    off("media")
    r = up(ogg, "v.ogg")
    assert r.status_code == 403 and r.get_json()["module"] == "media"
    # Diagrams and maths are text in the note: saving one works the same with the module off.
    off("diagrams"), off("math")
    n = client.post("/api/notes", headers=user_h, json={"title": "T", "content": "```mermaid\ngraph TD\n```\n$x^2$"})
    assert n.status_code == 201
    client.put("/api/modules/attachments", headers=user_h, json={"enabled": True})
    assert up(pdf, "a.pdf", "?kind=file").status_code == 201


def test_ai_module_is_the_ai_apps_switches(client, user_h, admin_h):
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["enabled"] is False
    # "Allow AI apps" and the module switch are one setting.
    client.put("/api/mcp/settings", headers=user_h, json={"enabled": True})
    assert mods(client, user_h)["ai"]["enabled"] is True
    client.put("/api/modules/ai", headers=user_h, json={"enabled": False})
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["enabled"] is False
    assert client.get("/api/auth/me", headers=user_h).get_json()["mcp_enabled"] is False
    # Creating a token is an opt-in.
    r = client.post("/api/mcp/tokens", headers=user_h, json={"name": "t", "days": 30})
    assert r.status_code == 201 and mods(client, user_h)["ai"]["enabled"] is True
    # The admin's server switch is the module's policy, and turning it back on keeps people's own choice.
    client.put("/api/admin/mcp", headers=admin_h, json={"enabled": False})
    assert mods(client, user_h)["ai"] == {"id": "ai", "enabled": False, "locked": True, "reason": "admin_off"}
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["globally_enabled"] is False
    assert client.get("/api/admin/modules", headers=admin_h).get_json()[-1]["policy"] == "off"
    client.put("/api/admin/mcp", headers=admin_h, json={"enabled": True})
    assert {x["id"]: x for x in client.get("/api/admin/modules", headers=admin_h).get_json()}["ai"]["policy"] == "available"
    assert mods(client, user_h)["ai"]["enabled"] is True
    client.put("/api/admin/modules/ai", headers=admin_h, json={"policy": "off"})
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["globally_enabled"] is False


def test_live_editing_follows_the_note_owner(client, user_h):
    from .test_live import Ed, _note, _reg
    bob_h = _reg(client, "bob")
    nid = _note(client, user_h)
    client.post(f"/api/notes/{nid}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    # Bob's own switch only covers his own notes: he still joins Alice's live session.
    client.put("/api/modules/live", headers=bob_h, json={"enabled": False})
    a, b = Ed(client, user_h, nid), Ed(client, bob_h, nid)
    a.poll()
    b.poll()
    b.type(5, "!")
    b.poll()
    # Alice turns it off: everyone on her note falls back to ordinary sync, and what was typed is in the note.
    client.put("/api/modules/live", headers=user_h, json={"enabled": False})
    assert "Live editing is turned off" in a.poll(status=403)["error"]
    assert "code" not in b.poll(status=403)  # not the caller's own module, so the app needn't refresh
    assert client.get(f"/api/notes/{nid}", headers=bob_h).get_json()["content"] == "hello!"
    r = client.put(f"/api/notes/{nid}", headers=bob_h, json={"content": "hello!?", "base_content": "hello!"})
    assert r.status_code == 200
    mine = _note(client, bob_h)
    Ed(client, bob_h, mine).poll(status=403)
