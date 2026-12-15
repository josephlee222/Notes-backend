"""Feature modules: the admin's policy, each user's choice, and what turning one off refuses (API and MCP)."""
from .conftest import login
from .test_mcp import call, mcp_client, new_note, pat, rpc  # noqa: F401 (fixture)


def mods(client, h):
    return {m["id"]: m for m in client.get("/api/auth/me", headers=h).get_json()["modules"]}


def test_defaults_and_user_switch(client, user_h):
    m = mods(client, user_h)
    assert set(m) == {"tasks", "graph", "templates", "marketplace"}
    assert all(v["enabled"] and not v["locked"] and v["reason"] is None for v in m.values())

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
    text, _ = call(mcp_client, token, "agenda", start="2026-12-14", end="2026-12-16")
    assert "Tasks due" in text
    client.put("/api/modules/tasks", headers=user_h, json={"enabled": False})
    text, err = call(mcp_client, token, "agenda", start="2026-12-14", end="2026-12-16")
    assert not err and "Due" in text and "Tasks due" not in text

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
