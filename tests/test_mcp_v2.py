"""MCP improvements: label limits, refresh grace, batch/title/link/agenda tools, notebooks, marketplace,
comment deletion, bulk changes and admin stats."""
import re

from app.extensions import db
from app.models import McpAudit, McpGrant, Note, Notebook, TemplateListing

from .test_mcp import authorize, call, exchange, mcp_client, new_note, pat, register_client, rpc  # noqa: F401


def confirm(c, token, name, **args):
    text, err = call(c, token, name, **args)
    assert not err, text
    m = re.search(r'confirm_token="([^"]+)"', text)
    assert m, text
    return call(c, token, name, confirm_token=m.group(1), **args)


def grant_for(app, token_prefix=None):
    with app.app_context():
        return McpGrant.query.order_by(McpGrant.id.desc()).first().id


def test_label_limit(app, client, user_h, mcp_client):
    work = new_note(client, user_h, title="Work plan", content="quarterly goals", tags=["work"])
    sub = new_note(client, user_h, title="Work sub", content="goals too", tags=["work/projects"])
    home = new_note(client, user_h, title="Home plan", content="goals at home", tags=["home"])
    token = pat(client, user_h, scopes=("notes:read", "notes:write", "notes:trash", "notes:share"))
    gid = grant_for(app)
    r = client.patch(f"/api/mcp/grants/{gid}", headers=user_h, json={"label_limit": "work"})
    assert r.status_code == 400
    r = client.patch(f"/api/mcp/grants/{gid}", headers=user_h, json={"label_limit": ["Work", "work", " "]})
    assert r.status_code == 200 and r.get_json()["label_limit"] == ["Work"]

    text, _ = call(mcp_client, token, "search_notes", query="goals")
    assert "Work plan" in text and "Work sub" in text and "Home plan" not in text
    text, err = call(mcp_client, token, "get_note", note_id=home["id"])
    assert err and "not found" in text.lower()
    text, err = call(mcp_client, token, "add_comment", note_id=home["id"], body="hi")
    assert err and "not found" in text.lower()
    text, _ = call(mcp_client, token, "list_labels")
    assert "home" not in text and "work" in text
    # New notes land inside the limit; edits can't move a note out of it.
    text, err = call(mcp_client, token, "create_note", title="Fresh", content="x")
    assert not err
    with app.app_context():
        assert Note.query.filter_by(title="Fresh").first().tags == ["Work"]
    text, err = call(mcp_client, token, "set_note_properties", note_ids=[work["id"]], remove_labels=["work"])
    assert err and "only use notes under" in text
    text, err = call(mcp_client, token, "rename_label", old="home", new="house")
    assert err
    text, err = call(mcp_client, token, "trash_note", note_ids=[home["id"]])
    assert err and "not found" in text.lower()
    # Back to everything.
    assert client.patch(f"/api/mcp/grants/{gid}", headers=user_h, json={"label_limit": None}).status_code == 200
    text, _ = call(mcp_client, token, "search_notes", query="goals")
    assert "Home plan" in text and sub["id"]


def test_pat_with_label_limit(client, user_h):
    r = client.post("/api/mcp/tokens", headers=user_h, json={"name": "t", "days": 30, "label_limit": ["a"]})
    assert r.status_code == 201 and r.get_json()["label_limit"] == ["a"]


def test_refresh_retry_is_tolerated(client, user_h, mcp_client):
    cid = register_client(client)
    q, verifier, _ = authorize(client, user_h, cid)
    tok = exchange(client, cid, q["code"], verifier).get_json()
    first = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    second = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    assert first.status_code == 200 and second.status_code == 200
    for r in (first, second):
        assert rpc(mcp_client, r.get_json()["access_token"], "tools/list").status_code == 200


def test_batch_title_links_graph_agenda(client, user_h, mcp_client):
    a = new_note(client, user_h, title="Alpha", content="see [[Beta]] and [[Missing page]]")
    b = new_note(client, user_h, title="Beta", content="back to [[Alpha]]")
    new_note(client, user_h, title="Lonely", content="nothing")
    new_note(client, user_h, title="Alpha notes extra", content="x",
             reminder_at="2020-01-01T00:00:00Z")
    token = pat(client, user_h)
    text, err = call(mcp_client, token, "get_notes", note_ids=[a["id"], b["id"], "00000000-0000-0000-0000-000000000000"])
    assert not err and "# Alpha" in text and "# Beta" in text and "not available" in text
    text, _ = call(mcp_client, token, "find_note", title="alpha")
    assert text.startswith("Exact title match") and "Alpha notes extra" in text.split("Titles containing it")[1]
    text, _ = call(mcp_client, token, "find_note", title="nothing")
    assert "Lonely" in text
    text, _ = call(mcp_client, token, "note_links", note_id=a["id"])
    assert "Beta" in text.split("Linked from")[0] and "[[Missing page]]" in text
    text, _ = call(mcp_client, token, "graph_overview")
    assert "Most connected" in text and "Lonely" in text and "[[Missing page]]" in text
    text, _ = call(mcp_client, token, "agenda", start="2019-12-31T00:00:00Z", end="2020-01-02T00:00:00Z")
    assert "Reminders:\n- 2020-01-01T00:00:00Z · **Alpha notes extra**" in text


def test_notebook_tools(app, client, user_h, mcp_client):
    new_note(client, user_h, title="Ch 1", content="one", tags=["book"])
    token = pat(client, user_h, scopes=("notes:read", "notes:write"))
    text, err = call(mcp_client, token, "publish_notebook", label="book")
    assert err and "share" in text
    token = pat(client, user_h, scopes=("notes:read", "notes:write", "notes:share"))
    text, err = call(mcp_client, token, "publish_notebook", label="book", title="My Book")
    assert not err and "Ch 1" in text and "Nothing has changed" in text
    text, err = confirm(mcp_client, token, "publish_notebook", label="book", title="My Book")
    assert not err and "My Book" in text
    with app.app_context():
        nb = Notebook.query.filter_by(label="book").one()
        nb_id = nb.id
    text, _ = call(mcp_client, token, "list_notebooks")
    assert "My Book" in text and "1 note(s)" in text
    text, err = call(mcp_client, token, "update_notebook", notebook_id=nb_id, description="Stories")
    assert not err and "Stories" in text
    text, err = confirm(mcp_client, token, "unpublish_notebook", notebook_id=nb_id)
    assert not err
    with app.app_context():
        assert Notebook.query.count() == 0


def test_marketplace_tools(app, client, user_h, mcp_client):
    src = new_note(client, user_h, title="Standup", content="## Yesterday\n## Today")
    token = pat(client, user_h, scopes=("notes:read", "notes:write", "notes:share"))
    text, err = confirm(mcp_client, token, "publish_template", note_id=src["id"], category="work")
    assert not err and "Standup" in text
    text, _ = call(mcp_client, token, "browse_marketplace", query="standup")
    assert "written by other Notes users" in text
    tid = re.search(r"template `([^`]+)`", text).group(1)
    text, _ = call(mcp_client, token, "get_marketplace_template", template_id=tid)
    assert "## Yesterday" in text
    text, err = call(mcp_client, token, "install_template", template_id=tid)
    assert not err
    with app.app_context():
        assert db.session.get(TemplateListing, tid).installs == 1
        assert Note.query.filter_by(title="Standup", is_template=True).count() == 1


def test_delete_comment_and_bulk(app, client, user_h, mcp_client):
    n1 = new_note(client, user_h, title="Trip one", content="trip", tags=["travel"])
    new_note(client, user_h, title="Trip two", content="trip", tags=["travel"])
    token = pat(client, user_h)
    text, _ = call(mcp_client, token, "add_comment", note_id=n1["id"], body="remove me")
    cid = int(re.search(r"Comment (\d+)", text).group(1))
    text, err = confirm(mcp_client, token, "delete_comment", note_id=n1["id"], comment_id=cid)
    assert not err
    assert "No comments" in call(mcp_client, token, "list_comments", note_id=n1["id"])[0]

    text, err = call(mcp_client, token, "update_notes_matching", label="travel")
    assert err and "Nothing to change" in text
    text, err = confirm(mcp_client, token, "update_notes_matching", label="travel", add_labels=["2027"],
                        set_archived=True)
    assert not err and "Changed 2 note(s)" in text
    with app.app_context():
        notes = Note.query.filter(Note.title.like("Trip%")).all()
        assert all(n.archived and "2027" in n.tags for n in notes)


def test_admin_stats_and_durations(app, client, user_h, admin_h, mcp_client):
    token = pat(client, user_h)
    call(mcp_client, token, "list_labels")
    call(mcp_client, token, "get_note", note_id="00000000-0000-0000-0000-000000000000")
    data = client.get("/api/admin/mcp", headers=admin_h).get_json()
    assert data["errors_24h"] == 1 and data["recent_errors"][0]["tool"] == "get_note"
    assert {t["tool"] for t in data["tools_24h"]} >= {"list_labels", "get_note"}
    with app.app_context():
        assert all(a.duration_ms is not None for a in McpAudit.query.all())
