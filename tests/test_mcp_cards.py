"""Interactive cards (MCP Apps): who gets them, the card page, card payloads and the cards' own actions."""
import time

import pytest
from starlette.testclient import TestClient

from app.extensions import db
from app.models import McpAudit, McpGrant
from app.tasks import toggle
from mcp_server.views import changed_lines, plain_snippet

from .test_mcp import MCP, call, new_note, pat, rpc

UI = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
HTML = "<!doctype html><html><body><div id=root></div></body></html>"


@pytest.fixture
def cards(app, tmp_path):
    path = tmp_path / "app.html"
    path.write_text(HTML)
    app.config["MCP_UI_BUNDLE"] = str(path)
    from mcp_server.app import build
    with TestClient(build(app), base_url=MCP) as c:
        yield c


def initialize(c, token, capabilities=UI, name="Claude"):
    r = rpc(c, token, "initialize", {"protocolVersion": "2025-11-25", "capabilities": capabilities,
                                    "clientInfo": {"name": name, "version": "1.2.3"}})
    assert r.status_code == 200, r.text


def wait_capable(app, value=True):
    for _ in range(40):
        with app.app_context():
            g = McpGrant.query.order_by(McpGrant.id.desc()).first()
            if g.ui_capable is value:
                return g
        time.sleep(0.05)
    raise AssertionError("grant.ui_capable not recorded")


def raw_call(c, token, name, **args):
    r = rpc(c, token, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def tools(c, token):
    return {t["name"]: t for t in rpc(c, token, "tools/list").json()["result"]["tools"]}


GROCERIES = "- [ ] Milk\n- [x] Bread\n\n```\n- [ ] not a task\n```\n- [ ] Eggs 📅 2026-12-24"


def test_helpers():
    new, line, _, item = toggle(GROCERIES, 0, "- [ ] Milk", True)
    assert new.split("\n")[0] == "- [x] Milk" and line == 0 and item == "Milk"
    # The note moved on: the same line is found again nearby.
    moved = "- [ ] Butter\n" + GROCERIES
    new, line, _, _ = toggle(moved, 0, "- [ ] Milk", True)
    assert line == 1 and new.split("\n")[1] == "- [x] Milk"
    assert toggle(GROCERIES, 0, "- [ ] Cheese", True) is None
    assert toggle(GROCERIES, 4, "- [ ] not a task", True) is None  # inside a code block
    assert changed_lines("a\nb", "a\nb\nc\nd") == [2, 3]
    assert changed_lines("a\nb\nc", "a\nX\nc") == [1, 1]
    assert changed_lines("same", "same") is None
    assert plain_snippet("## Day 1\n- [ ] Buy [card](http://x)\n![i](http://u)\n```\ncode\n```") == "Day 1 · Buy card"
    assert plain_snippet("- [ ] Pay rent 📅 2026-07-02, then call Tom") == "Pay rent, then call Tom"
    # A table as the web app writes it: a dash per column, and <br> between the lines of a cell.
    assert plain_snippet("| Day | Plan |\n| - | :-: |\n| Mon | Run<br>Swim |\n- item") == "Day Plan · Mon Run Swim · item"
    assert plain_snippet("See [[Hotel notes]] and [[Hotel notes|our hotel]]") == "See Hotel notes and our hotel"


def test_card_links_only_for_people_who_get_cards(app, client, admin_h, user_h, cards):
    admin = pat(client, admin_h)
    listed = tools(cards, admin)
    uri = listed["get_note"]["_meta"]["ui"]["resourceUri"]
    assert uri.startswith("ui://notes/app-") and uri.endswith(".html")
    assert listed["ui_toggle_task"]["_meta"]["ui"]["visibility"] == ["app"]
    assert "ui" not in (listed["list_labels"].get("_meta") or {})
    # Cards start with admins only: everyone else gets plain tools and no card actions.
    alice = pat(client, user_h)
    plain = tools(cards, alice)
    assert "ui" not in (plain["get_note"].get("_meta") or {}) and "ui_toggle_task" not in plain
    assert len(plain) == 42  # model tools only (list_tasks joined in phase 2)

    page = rpc(cards, admin, "resources/read", {"uri": uri}).json()["result"]["contents"][0]
    assert page["mimeType"] == "text/html;profile=mcp-app" and page["text"] == HTML
    assert page["_meta"]["ui"]["csp"] == {"connectDomains": [], "resourceDomains": ["https://notes-api.cat2.link"]}


def test_cards_only_for_apps_that_can_show_them(app, client, admin_h, cards):
    n = new_note(client, admin_h, title="Groceries", content=GROCERIES, tags=["home"])
    token = pat(client, admin_h)
    # The app hasn't said it can show cards: text only.
    res = raw_call(cards, token, "get_note", note_id=n["id"])
    assert "structuredContent" not in res and "Milk" in res["content"][0]["text"]

    initialize(cards, token)
    g = wait_capable(app)
    assert (g.client_name, g.client_version) == ("Claude", "1.2.3")
    res = raw_call(cards, token, "get_note", note_id=n["id"])
    card = res["structuredContent"]
    assert card["card"] == "note" and card["v"] == 1 and card["can_edit"] is True
    assert card["note"]["content"] == GROCERIES and card["note"]["labels"] == ["home"]
    assert card["note"]["link"].endswith(f"/note/{n['id']}?from=ai") and card["image_origin"]
    assert "Milk" in res["content"][0]["text"]  # the model's text is unchanged

    res = raw_call(cards, token, "append_to_note", note_id=n["id"], text="- [ ] Jam")
    assert res["structuredContent"]["change"]["kind"] == "appended"
    assert res["structuredContent"]["change"]["lines"] == [8, 8]  # after the blank separator line

    for i in range(25):
        new_note(client, admin_h, title=f"Extra {i}", content="x")
    res = raw_call(cards, token, "search_notes", query="", limit=20)
    lst = res["structuredContent"]
    assert lst["card"] == "list" and len(lst["items"]) == 20 and lst["total"] == 26
    assert lst["more"] == {"query": "", "archived": "exclude", "templates": "exclude", "cursor": 20, "limit": 20} \
        or lst["more"]["cursor"] == 20
    page = raw_call(cards, token, "ui_list_notes", **lst["more"])["structuredContent"]
    assert len(page["items"]) == 6 and page["more"] is None
    groceries = next(it for it in lst["items"] + page["items"] if it["id"] == n["id"])
    assert groceries["tasks"] == {"done": 1, "total": 4} and groceries["snippet"].startswith("Milk")

    with app.app_context():
        rows = McpAudit.query.filter(McpAudit.view.isnot(None)).all()
        assert {r.view for r in rows} == {"note", "list"}


def test_tick_from_a_card(app, client, admin_h, cards):
    n = new_note(client, admin_h, title="Groceries", content=GROCERIES)
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    res = raw_call(cards, token, "ui_toggle_task", note_id=n["id"], line=0, text="- [ ] Milk", checked=True)
    assert not res.get("isError") and res["structuredContent"]["note"]["content"].startswith("- [x] Milk")
    res = raw_call(cards, token, "ui_toggle_task", note_id=n["id"], line=0, text="- [ ] Milk", checked=True)
    assert res["isError"] and "changed" in res["content"][0]["text"]
    r = client.get(f"/api/mcp/grants/{wait_capable(app).id}/activity", headers=admin_h).get_json()
    tick = next(a for a in r["activity"] if a["tool"] == "ui_toggle_task" and a["outcome"] == "ok")
    assert tick["from_card"] and tick["summary"] == "ticked Milk"

    # Read-only connections can't tick.
    ro = pat(client, admin_h, scopes=("notes:read",))
    initialize(cards, ro)
    wait_capable(app)
    res = raw_call(cards, ro, "ui_toggle_task", note_id=n["id"], line=1, text="- [x] Bread", checked=False)
    assert res["isError"] and "isn't allowed" in res["content"][0]["text"]
    assert raw_call(cards, ro, "get_note", note_id=n["id"])["structuredContent"]["can_edit"] is False


def test_switches(app, client, admin_h, user_h, cards):
    n = new_note(client, admin_h, title="Note", content="- [ ] one")
    token = pat(client, admin_h)
    initialize(cards, token)
    g = wait_capable(app)

    # The user's own switch.
    r = client.put("/api/mcp/settings", headers=admin_h, json={"views_enabled": False}).get_json()
    assert r["views_enabled"] is False and r["views_available"] is True
    assert "structuredContent" not in raw_call(cards, token, "get_note", note_id=n["id"])
    res = raw_call(cards, token, "ui_open_note", note_id=n["id"])
    assert res["isError"] and "turned off" in res["content"][0]["text"]
    assert "ui_open_note" not in tools(cards, token)
    client.put("/api/mcp/settings", headers=admin_h, json={"views_enabled": True})

    # The app's switch.
    r = client.patch(f"/api/mcp/grants/{g.id}", headers=admin_h, json={"views_enabled": False}).get_json()
    assert r["views_enabled"] is False and r["ui_capable"] is True and r["client_name"] == "Claude"
    assert "structuredContent" not in raw_call(cards, token, "get_note", note_id=n["id"])
    client.patch(f"/api/mcp/grants/{g.id}", headers=admin_h, json={"views_enabled": True})
    assert "structuredContent" in raw_call(cards, token, "get_note", note_id=n["id"])

    # The admin's rollout mode.
    over = client.get("/api/admin/mcp", headers=admin_h).get_json()["cards"]
    assert over["mode"] == "admins" and over["built"] and over["stats"]["shown"] >= 1
    assert client.put("/api/admin/mcp", headers=admin_h, json={"cards_mode": "nope"}).status_code == 400
    assert client.put("/api/admin/mcp", headers=user_h, json={"cards_mode": "everyone"}).status_code == 403
    client.put("/api/admin/mcp", headers=admin_h, json={"cards_mode": "everyone"})
    alice = pat(client, user_h)
    assert "ui_toggle_task" in tools(cards, alice)
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["views_available"] is True
    client.put("/api/admin/mcp", headers=admin_h, json={"cards_mode": "off"})
    assert "structuredContent" not in raw_call(cards, token, "get_note", note_id=n["id"])
    assert "ui_toggle_task" not in tools(cards, token)

    # The server switch.
    client.put("/api/admin/mcp", headers=admin_h, json={"cards_mode": "everyone"})
    app.config["MCP_APPS_ENABLED"] = False
    assert "structuredContent" not in raw_call(cards, token, "get_note", note_id=n["id"])


def test_no_bundle_no_cards(client, admin_h, app, tmp_path):
    app.config["MCP_UI_BUNDLE"] = str(tmp_path / "missing.html")
    from mcp_server.app import build
    token = pat(client, admin_h)
    with TestClient(build(app), base_url=MCP) as c:
        listed = tools(c, token)
    assert "ui_toggle_task" not in listed and "ui" not in (listed["get_note"].get("_meta") or {})


def test_locked_notes_stay_closed(app, client, admin_h, cards):
    from app.models import Note
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    n = new_note(client, admin_h, title="Secret", content="ciphertext")
    with app.app_context():
        db.session.get(Note, n["id"]).locked = True
        db.session.commit()
    items = raw_call(cards, token, "search_notes", query="")["structuredContent"]["items"]
    item = next(i for i in items if i["id"] == n["id"])
    assert item["locked"] and item["snippet"] == "" and item["title"] == ""
    assert raw_call(cards, token, "ui_open_note", note_id=n["id"])["isError"]
    assert raw_call(cards, token, "get_note", note_id=n["id"])["isError"]


def grant_with(app, client, h, cards, labels=None):
    """A token whose app shows cards, limited to labels when given."""
    token = client.post("/api/mcp/tokens", headers=h, json={
        "name": "test", "scopes": ["notes:read", "notes:write"], "days": 30, "label_limit": labels}).get_json()["token"]
    initialize(cards, token)
    wait_capable(app)
    return token


def test_links_to_other_notes(app, client, admin_h, user_h, cards):
    hotel = new_note(client, admin_h, title="Hotel notes", content="x", tags=["trip/2026"])
    accents = new_note(client, admin_h, title="Übersicht", content="x", tags=["trip"])
    private = new_note(client, admin_h, title="Diary", content="x", tags=["home"])
    new_note(client, admin_h, title="Safe code", content="1234", tags=["trip"], locked=True)
    gone = new_note(client, admin_h, title="Old plan", content="x", tags=["trip"])
    client.delete(f"/api/notes/{gone['id']}", headers=admin_h)
    new_note(client, admin_h, title="", content="untitled", tags=["trip"])
    # Someone else's note is nobody's business here, unless it is shared.
    new_note(client, user_h, title="Alice only", content="x")
    shared = new_note(client, user_h, title="Alice shares", content="x")
    client.post(f"/api/notes/{shared['id']}/collaborators", headers=user_h, json={"username": "admin", "permission": "view"})
    text = (f"[[hotel notes|our hotel]] [[ Hotel notes ]] [[übersicht]] [[{private['id']}]] [[Diary]] [[Safe code]]"
            " [[Old plan]] [[Alice only]] [[Alice shares]] [[Trip]] [[Nowhere]] [[ ]]")
    trip = new_note(client, admin_h, title="Trip", content=text, tags=["trip"])

    links = raw_call(cards, grant_with(app, client, admin_h, cards), "get_note",
                     note_id=trip["id"])["structuredContent"]["note"]["links"]
    assert links == {"hotel notes": hotel["id"], "Hotel notes": hotel["id"], "übersicht": accents["id"],
                     private["id"]: private["id"], "Diary": private["id"], "Alice shares": shared["id"]}

    # A connection limited to a label only hears of notes under it, also when a card asks.
    limited = grant_with(app, client, admin_h, cards, ["trip"])
    links = raw_call(cards, limited, "ui_open_note", note_id=trip["id"])["structuredContent"]["note"]["links"]
    assert links == {"hotel notes": hotel["id"], "Hotel notes": hotel["id"], "übersicht": accents["id"]}
    assert raw_call(cards, limited, "ui_open_note", note_id=private["id"])["isError"]

    # Two notes with one title: the one written in last.
    again = new_note(client, admin_h, title="HOTEL NOTES", content="y", tags=["trip"])
    client.patch(f"/api/notes/{hotel['id']}", headers=admin_h, json={"pinned": True})  # not written in
    links = raw_call(cards, limited, "ui_open_note", note_id=trip["id"])["structuredContent"]["note"]["links"]
    assert links["Hotel notes"] == again["id"]


def test_cards_show_when_a_note_was_edited(app, client, admin_h, cards):
    from datetime import timedelta

    from app.models import Note, iso, utcnow
    n = new_note(client, admin_h, title="Plan", content="- [ ] one")
    locked = new_note(client, admin_h, title="Secret", content="1234", locked=True)
    now = utcnow()
    written = now - timedelta(days=5)
    with app.app_context():  # written five days ago, a new version (a pin, say) today
        for i in (n["id"], locked["id"]):
            db.session.get(Note, i).edited_at = written
        db.session.commit()
    token = grant_with(app, client, admin_h, cards)
    note = raw_call(cards, token, "get_note", note_id=n["id"])["structuredContent"]["note"]
    assert note["edited_at"] == iso(written) and note["updated_at"] > note["edited_at"]
    items = raw_call(cards, token, "search_notes", query="")["structuredContent"]["items"]
    assert [i["edited_at"] for i in items] == [iso(written)] * 2
    agenda = raw_call(cards, token, "agenda", start=iso(now - timedelta(days=9)), end=iso(now + timedelta(days=1)))
    assert [e["at"] for e in agenda["structuredContent"]["edits"]] == [iso(written)]
