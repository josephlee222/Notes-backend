"""MCP server, its OAuth authorization server, access tokens and the AI settings endpoints."""
import base64
import hashlib
import io
import json
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image as PILImage
from starlette.testclient import TestClient

from app.extensions import db
from app.models import McpAudit, McpGrant, Note, NoteVersion, User

from .conftest import login

MCP = "https://notes-mcp.cat2.link"
HDR = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}


@pytest.fixture
def mcp_client(app):
    from mcp_server.app import build
    with TestClient(build(app), base_url=MCP) as c:
        yield c


def rpc(c, token, method, params=None, _id=[0]):
    _id[0] += 1
    h = dict(HDR)
    if token:
        h["Authorization"] = f"Bearer {token}"
    return c.post("/mcp", json={"jsonrpc": "2.0", "id": _id[0], "method": method, "params": params or {}}, headers=h)


def call(c, token, name, **args):
    r = rpc(c, token, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res["content"][0]["text"], res.get("isError", False)


def pat(client, h, scopes=("notes:read", "notes:write"), days=30):
    r = client.post("/api/mcp/tokens", headers=h, json={"name": "test", "scopes": list(scopes), "days": days})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["token"]


def new_note(client, h, **fields):
    import uuid
    nid = str(uuid.uuid4())
    r = client.put(f"/api/notes/{nid}", headers=h, json=fields)
    assert r.status_code in (200, 201), r.get_json()
    return r.get_json()


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register_client(client, redirect="https://claude.ai/api/mcp/auth_callback", name="Claude"):
    r = client.post("/oauth/register", json={"redirect_uris": [redirect], "client_name": name,
                                              "token_endpoint_auth_method": "none"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["client_id"]


def authorize(client, h, client_id, redirect="https://claude.ai/api/mcp/auth_callback",
              scope="notes:read notes:write offline_access", approve=True, scopes=None, enable_ai=True,
              challenge=None, **extra):
    verifier, ch = pkce()
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "xyz",
              "code_challenge": challenge or ch, "code_challenge_method": "S256", "scope": scope,
              "resource": "https://notes-mcp.cat2.link/mcp", **extra}
    r = client.get("/oauth/authorize", query_string=params)
    assert r.status_code == 302, r.data
    loc = urlparse(r.headers["Location"])
    assert loc.netloc == "notes.cat2.link" and loc.path == "/oauth/authorize"
    req = parse_qs(loc.query)["request"][0]
    info = client.get("/api/oauth/request", headers=h, query_string={"request": req})
    assert info.status_code == 200, info.get_json()
    body = {"request": req, "approve": approve, "enable_ai": enable_ai}
    if scopes is not None:
        body["scopes"] = scopes
    r = client.post("/api/oauth/consent", headers=h, json=body)
    assert r.status_code == 200, r.get_json()
    back = urlparse(r.get_json()["redirect_url"])
    q = {k: v[0] for k, v in parse_qs(back.query).items()}
    assert q["state"] == "xyz" and q["iss"] == "https://notes-api.cat2.link"
    return q, verifier, info.get_json()


def exchange(client, client_id, code, verifier, redirect="https://claude.ai/api/mcp/auth_callback"):
    return client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                             "code_verifier": verifier, "client_id": client_id,
                                             "redirect_uri": redirect,
                                             "resource": "https://notes-mcp.cat2.link/mcp"})


# ---- OAuth ---------------------------------------------------------------------

def test_metadata(client, mcp_client):
    m = client.get("/.well-known/oauth-authorization-server").get_json()
    assert m["issuer"] == "https://notes-api.cat2.link"
    assert m["code_challenge_methods_supported"] == ["S256"]
    assert m["token_endpoint_auth_methods_supported"] == ["none"]
    assert m["client_id_metadata_document_supported"] is True
    assert "offline_access" in m["scopes_supported"]
    prm = mcp_client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == "https://notes-mcp.cat2.link/mcp"
    assert prm["authorization_servers"] == ["https://notes-api.cat2.link"]
    assert "notes:trash" in prm["scopes_supported"]
    r = rpc(mcp_client, None, "tools/list")
    assert r.status_code == 401
    assert 'resource_metadata="https://notes-mcp.cat2.link/.well-known/oauth-protected-resource/mcp"' \
        in r.headers["www-authenticate"]


def test_full_oauth_flow_and_refresh_rotation(client, user_h, mcp_client):
    cid = register_client(client)
    q, verifier, info = authorize(client, user_h, cid)
    assert info["client_name"] == "Claude" and info["redirect_host"] == "claude.ai"
    assert {s["scope"]: s["default"] for s in info["scopes"]}["notes:trash"] is False
    r = exchange(client, cid, q["code"], verifier)
    assert r.status_code == 200, r.get_json()
    tok = r.get_json()
    assert tok["token_type"] == "Bearer" and tok["refresh_token"].startswith("ntr_")
    assert r.headers["Cache-Control"] == "no-store"
    assert tok["scope"].split() == ["notes:read", "notes:write", "offline_access"]
    text, err = call(mcp_client, tok["access_token"], "create_note", title="From Claude", content="hi")
    assert not err and "From Claude" in text
    # The code is single use; a second use disconnects the app.
    assert exchange(client, cid, q["code"], verifier).get_json()["error"] == "invalid_grant"
    assert rpc(mcp_client, tok["access_token"], "tools/list").status_code == 401

    q, verifier, _ = authorize(client, user_h, cid)
    tok = exchange(client, cid, q["code"], verifier).get_json()
    r = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                          "client_id": cid})
    new = r.get_json()
    assert r.status_code == 200 and new["refresh_token"] != tok["refresh_token"]
    assert rpc(mcp_client, new["access_token"], "tools/list").status_code == 200
    # A retry within the grace window gets fresh tokens instead of disconnecting the app.
    r = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    assert r.status_code == 200, r.get_json()
    assert rpc(mcp_client, r.get_json()["access_token"], "tools/list").status_code == 200
    # Reusing the rotated refresh token after the grace window revokes the whole connection.
    from datetime import timedelta
    from app.mcp_auth import hash_token
    from app.models import McpToken
    with client.application.app_context():
        row = db.session.get(McpToken, hash_token(tok["refresh_token"]))
        row.replaced_at = row.replaced_at - timedelta(minutes=5)
        db.session.commit()
    r = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    assert r.status_code == 400 and r.get_json()["error"] == "invalid_grant"
    assert rpc(mcp_client, new["access_token"], "tools/list").status_code == 401


def test_pkce_and_redirect_checks(client, user_h):
    cid = register_client(client)
    q, _verifier, _ = authorize(client, user_h, cid)
    assert exchange(client, cid, q["code"], "x" * 50).get_json()["error"] == "invalid_grant"
    # Unregistered redirect: error page, no redirect.
    r = client.get("/oauth/authorize", query_string={"client_id": cid, "redirect_uri": "https://evil.example/cb",
                                                     "response_type": "code", "code_challenge": "a" * 43,
                                                     "code_challenge_method": "S256"})
    assert r.status_code == 400 and "address" in r.text
    # The page for the person is in the language of their browser.
    for accept, lang, words in (("ja,en;q=0.5", "ja", "登録されていない"), ("fr,zh-TW;q=0.9,en;q=0.8", "zh-Hant", "未經登記"),
                                ("zh-CN", "zh-Hans", "未经登记"), ("zh-Hant-HK", "zh-Hant", "未經登記"),
                                ("fr", "en", "registered for"), ("", "en", "registered for")):
        r = client.get("/oauth/authorize", query_string={"client_id": cid, "redirect_uri": "https://evil.example/cb"},
                       headers={"Accept-Language": accept})
        assert r.status_code == 400 and f"<html lang={lang}>" in r.text and words in r.text, accept
    r = client.get("/oauth/authorize", query_string={"client_id": "nobody"}, headers={"Accept-Language": "ja"})
    assert r.status_code == 400 and "登録されていません" in r.text
    # Plain PKCE is refused with a redirect error.
    r = client.get("/oauth/authorize", query_string={"client_id": cid, "response_type": "code",
                                                     "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                                     "code_challenge": "a" * 43, "code_challenge_method": "plain"})
    assert r.status_code == 302 and "error=invalid_request" in r.headers["Location"]
    r = client.get("/oauth/authorize", query_string={"client_id": cid, "response_type": "code",
                                                     "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                                     "code_challenge": "a" * 43, "code_challenge_method": "S256",
                                                     "resource": "https://other.example/mcp"})
    assert "error=invalid_target" in r.headers["Location"]


def test_loopback_redirect_ignores_port(client, user_h):
    cid = register_client(client, redirect="http://localhost/callback", name="Claude Code")
    q, verifier, info = authorize(client, user_h, cid, redirect="http://localhost:53172/callback")
    assert info["redirect_kind"] == "loopback"
    r = exchange(client, cid, q["code"], verifier, redirect="http://localhost:53172/callback")
    assert r.status_code == 200


def test_consent_deny_scopes_and_ai_switch(client, user_h):
    cid = register_client(client)
    q, _, _ = authorize(client, user_h, cid, approve=False)
    assert q["error"] == "access_denied" and "code" not in q
    # Off until turned on: consent without enable_ai is refused.
    verifier, ch = pkce()
    r = client.get("/oauth/authorize", query_string={
        "response_type": "code", "client_id": cid, "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "code_challenge": ch, "code_challenge_method": "S256"})
    req = parse_qs(urlparse(r.headers["Location"]).query)["request"][0]
    assert client.post("/api/oauth/consent", headers=user_h,
                       json={"request": req, "approve": True}).status_code == 400
    # The user can narrow scopes but never widen them past the request.
    q, verifier, _ = authorize(client, user_h, cid, scope="notes:read notes:write notes:trash",
                               scopes=["notes:share"])
    tok = exchange(client, cid, q["code"], verifier).get_json()
    assert tok["scope"] == "notes:read" and "refresh_token" not in tok
    # Reconnecting reuses one connection per app.
    assert len(client.get("/api/mcp/apps", headers=user_h).get_json()["apps"]) == 1


def test_cimd_client(app, client, user_h, monkeypatch):
    from app import oauth
    url = "https://claude.ai/oauth/mcp-client-metadata"
    monkeypatch.setattr(oauth, "fetch_cimd", lambda u: {
        "client_id": url, "client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]})
    q, verifier, info = authorize(client, user_h, url)
    assert info["verified_identity"] is True and info["client_host"] == "claude.ai"
    assert exchange(client, url, q["code"], verifier).status_code == 200


def test_cimd_refuses_private_hosts(app):
    from app.oauth import OAuthError, fetch_cimd
    with app.app_context():
        for bad in ("http://example.com/c", "https://127.0.0.1/c", "https://localhost/c"):
            with pytest.raises(OAuthError):
                fetch_cimd(bad)


def test_password_change_disconnects(client, user_h, mcp_client):
    token = pat(client, user_h)
    assert rpc(mcp_client, token, "tools/list").status_code == 200
    r = client.put("/api/auth/me", headers=user_h, json={"current_password": "secret1", "new_password": "secret2"})
    assert r.status_code == 200
    assert rpc(mcp_client, token, "tools/list").status_code == 401


def test_tokens_are_not_interchangeable(client, user_h, mcp_client):
    token = pat(client, user_h)
    assert client.get("/api/notes", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert rpc(mcp_client, user_h["Authorization"].split()[1], "tools/list").status_code == 401


def test_personal_access_tokens(client, user_h, mcp_client):
    assert client.post("/api/mcp/tokens", headers=user_h, json={"name": "x", "days": 7}).status_code == 400
    token = pat(client, user_h)
    assert token.startswith("ntp_")
    listed = client.get("/api/mcp/tokens", headers=user_h).get_json()["tokens"]
    assert len(listed) == 1 and listed[0]["prefix"] == token[:12] and "token" not in listed[0]
    assert client.get("/api/mcp/settings", headers=user_h).get_json()["enabled"] is True
    assert client.delete(f"/api/mcp/grants/{listed[0]['id']}", headers=user_h).status_code == 200
    assert rpc(mcp_client, token, "tools/list").status_code == 401


# ---- tools ---------------------------------------------------------------------

def test_tool_list_and_annotations(client, user_h, mcp_client):
    token = pat(client, user_h)
    tools = {t["name"]: t for t in rpc(mcp_client, token, "tools/list").json()["result"]["tools"]}
    assert len(tools) == 43
    assert tools["get_note"]["annotations"]["readOnlyHint"] is True
    assert tools["trash_note"]["annotations"]["destructiveHint"] is True
    assert "permanent" not in " ".join(tools)


def test_read_tools_and_locked_notes(client, user_h, mcp_client):
    token = pat(client, user_h)
    n = new_note(client, user_h, title="Groceries", content="milk eggs", tags=["home"])
    secret = new_note(client, user_h, title="", content="", encrypted='{"ct":"SEALED"}', locked=True, tags=["home"])
    pinlocked = new_note(client, user_h, title="Diary", content="private words", locked=True)
    text, _ = call(mcp_client, token, "search_notes", query="milk")
    assert "Groceries" in text and n["id"] in text
    text, _ = call(mcp_client, token, "list_notes", label="home")
    assert "Locked note" in text and "SEALED" not in text
    for nid in (secret["id"], pinlocked["id"]):
        text, err = call(mcp_client, token, "get_note", note_id=nid)
        assert err and "locked" in text and "private" not in text
    assert "private" not in call(mcp_client, token, "search_notes", query="private")[0]
    text, _ = call(mcp_client, token, "get_note", note_id=n["id"])
    assert "milk eggs" in text and f"updated_at: {n['updated_at']}" in text
    assert "home (" in call(mcp_client, token, "list_labels")[0]


def test_write_tools_save_versions(app, client, user_h, mcp_client):
    token = pat(client, user_h)
    n = new_note(client, user_h, title="Plan", content="# Trip\n- flights\n\n# Food\n- pasta\n")
    text, err = call(mcp_client, token, "append_to_note", note_id=n["id"], text="- hotel", under_heading="Trip")
    assert not err, text
    got = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert got["content"].startswith("# Trip\n- flights\n- hotel\n\n# Food")
    with app.app_context():
        v = NoteVersion.query.filter_by(note_id=n["id"]).first()
        assert v.source == "test (access token)" and "hotel" not in v.content
    text, err = call(mcp_client, token, "replace_in_note", note_id=n["id"], find="- ", replace="* ")
    assert err and "exactly once" in text
    text, err = call(mcp_client, token, "update_note", note_id=n["id"], expected_updated_at=n["updated_at"],
                     content="overwrite")
    assert "changed since you read it" in text
    text, err = call(mcp_client, token, "update_note", note_id=n["id"], expected_updated_at=got["updated_at"],
                     title="Plan 2")
    assert not err and "Saved" in text
    assert "saved before" in call(mcp_client, token, "list_versions", note_id=n["id"])[0]
    text, err = call(mcp_client, token, "set_note_properties", note_ids=[n["id"]], add_labels=["travel"],
                     pinned=True)
    assert not err
    got = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
    assert got["pinned"] and "travel" in got["tags"]
    text, _ = call(mcp_client, token, "add_comment", note_id=n["id"], body="Book soon", quote="hotel")
    assert "Comment" in text
    assert "Book soon" in call(mcp_client, token, "list_comments", note_id=n["id"])[0]
    text, _ = call(mcp_client, token, "create_note", title="New", content="- [ ] a", labels=["x"],
                   reminder_at="2030-01-01T09:00:00Z")
    assert "Created" in text
    assert "New" in call(mcp_client, token, "list_reminders", start="2029-12-01T00:00:00Z",
                         end="2030-02-01T00:00:00Z")[0]


def test_collaborator_permissions(client, user_h, mcp_client):
    bob_h = login(client, *_make_user(client, "bob"))
    n = new_note(client, user_h, title="Shared", content="team stuff")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    token = pat(client, bob_h)
    text, err = call(mcp_client, token, "get_note", note_id=n["id"])
    assert not err and "shared by alice (view only)" in text
    text, err = call(mcp_client, token, "append_to_note", note_id=n["id"], text="hack")
    assert err and "view access" in text
    token_all = pat(client, bob_h, scopes=("notes:read", "notes:write", "notes:trash", "notes:share"))
    text, err = call(mcp_client, token_all, "trash_note", note_ids=[n["id"]])
    assert err and "owner" in text


def _make_user(client, name):
    client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return name, "secret1"


def test_trash_confirmation_flow(app, client, user_h, mcp_client):
    token = pat(client, user_h, scopes=("notes:read", "notes:write", "notes:trash"))
    a = new_note(client, user_h, title="Old A", content="a")
    b = new_note(client, user_h, title="Old B", content="b")
    text, err = call(mcp_client, token, "trash_note", note_ids=[a["id"], b["id"]])
    assert not err and "Nothing has changed yet" in text and "Old A, Old B" in text
    assert client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["deleted"] is False
    tok = text.split('confirm_token="')[1].split('"')[0]
    text, err = call(mcp_client, token, "trash_note", note_ids=[a["id"]], confirm_token=tok)
    assert err and "does not match" in text
    text, err = call(mcp_client, token, "trash_note", note_ids=[b["id"], a["id"]], confirm_token=tok)
    assert not err and "Moved 2" in text
    assert client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["deleted"] is True
    assert "Old A" in call(mcp_client, token, "list_trash")[0]
    assert not call(mcp_client, token, "restore_from_trash", note_id=a["id"])[1]
    with app.app_context():
        outcomes = [r.outcome for r in McpAudit.query.filter_by(tool="trash_note").order_by(McpAudit.id)]
        assert outcomes == ["confirm", "error", "ok"]


def test_share_confirmation(client, user_h, mcp_client):
    _make_user(client, "carol")
    token = pat(client, user_h, scopes=("notes:read", "notes:share"))
    n = new_note(client, user_h, title="Recipe", content="soup")
    text, _ = call(mcp_client, token, "share_note", note_id=n["id"], username="carol", public_link=True)
    tok = text.split('confirm_token="')[1].split('"')[0]
    text, err = call(mcp_client, token, "share_note", note_id=n["id"], username="carol", public_link=True,
                     confirm_token=tok)
    assert not err and "public link: https://notes.cat2.link/s/" in text
    collab = client.get(f"/api/notes/{n['id']}/collaborators", headers=user_h).get_json()["collaborators"]
    assert collab[0]["username"] == "carol" and collab[0]["permission"] == "view"


def test_scopes_switches_and_audit(app, client, user_h, mcp_client, admin_h):
    token = pat(client, user_h, scopes=("notes:read",))
    n = new_note(client, user_h, title="Secret recipe", content="very secret text")
    text, err = call(mcp_client, token, "append_to_note", note_id=n["id"], text="x")
    assert err and "isn't allowed to create and edit notes" in text
    call(mcp_client, token, "get_note", note_id=n["id"])
    with app.app_context():
        rows = McpAudit.query.all()
        assert {r.outcome for r in rows} == {"denied", "ok"}
        assert all("secret" not in json.dumps(r.to_dict()).lower() for r in rows)
    client.put("/api/mcp/settings", headers=user_h, json={"enabled": False})
    text, err = call(mcp_client, token, "list_labels")
    assert err and "turned off" in text
    client.put("/api/mcp/settings", headers=user_h, json={"enabled": True})
    r = client.put("/api/admin/mcp", headers=admin_h, json={"enabled": False})
    assert r.get_json()["enabled"] is False
    assert "turned off" in call(mcp_client, token, "list_labels")[0]
    client.put("/api/admin/mcp", headers=admin_h, json={"enabled": True})
    overview = client.get("/api/admin/mcp", headers=admin_h).get_json()
    assert overview["calls_24h"] >= 2 and overview["users"][0]["username"] == "alice"
    grant_id = client.get("/api/mcp/tokens", headers=user_h).get_json()["tokens"][0]["id"]
    act = client.get(f"/api/mcp/grants/{grant_id}/activity", headers=user_h).get_json()["activity"]
    assert act[0]["tool"] == "get_note" and act[0]["note_ids"] == [n["id"]]
    uid = client.get("/api/auth/me", headers=user_h).get_json()["id"]
    assert client.delete(f"/api/admin/users/{uid}/mcp", headers=admin_h).get_json()["disconnected"] == 1
    assert rpc(mcp_client, token, "tools/list").status_code == 401


def test_rate_limit(app, client, user_h, mcp_client):
    app.config["MCP_CALLS_PER_MINUTE"] = 3
    token = pat(client, user_h)
    for _ in range(3):
        assert not call(mcp_client, token, "list_labels")[1]
    text, err = call(mcp_client, token, "list_labels")
    assert err and "Too many requests" in text


def test_upload_image(app, client, user_h, mcp_client):
    token = pat(client, user_h)
    buf = io.BytesIO()
    PILImage.new("RGB", (4, 4), "red").save(buf, "PNG")
    text, err = call(mcp_client, token, "upload_image", data_base64=base64.b64encode(buf.getvalue()).decode(),
                     filename="dot.png")
    assert not err and "![dot](https://notes-api.cat2.link/uploads/" in text
    text, err = call(mcp_client, token, "upload_image", data_base64=base64.b64encode(b"not an image").decode())
    assert err


def test_modern_protocol_client(app, client, user_h):
    """A 2026-07-28 (stateless, no initialize) client and a 2025-11-25 client both work."""
    import anyio
    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    from mcp_server.app import build
    token = pat(client, user_h)

    async def go(mode):
        asgi = build(app)
        async with asgi.router.router.lifespan_context(asgi.router):
            hc = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=asgi), base_url=MCP,
                                    headers={"Authorization": f"Bearer {token}"})
            async with Client(streamable_http_client(f"{MCP}/mcp", http_client=hc), mode=mode) as c:
                assert len((await c.list_tools()).tools) == 43
                r = await c.call_tool("create_note", {"title": mode, "content": "x"})
                assert not r.is_error
                assert len((await c.list_prompts()).prompts) == 7

    for mode in ("2026-07-28", "legacy"):
        anyio.run(go, mode)
    with app.app_context():
        assert Note.query.filter(Note.title.in_(["2026-07-28", "legacy"])).count() == 2


def test_prune(app, client, user_h):
    from datetime import timedelta

    from app.mcp_auth import prune
    from app.models import utcnow
    pat(client, user_h)
    with app.app_context():
        g = McpGrant.query.first()
        g.last_used_at = utcnow() - timedelta(days=100)
        db.session.commit()
        prune()
        assert db.session.get(McpGrant, g.id).revoked_at is not None
        assert db.session.get(User, g.user_id) is not None


def test_created_by_app(client, user_h, mcp_client):
    import uuid as _uuid
    cid = register_client(client)
    q, verifier, _ = authorize(client, user_h, cid)
    tok = exchange(client, cid, q["code"], verifier).get_json()
    text, err = call(mcp_client, tok["access_token"], "create_note", title="By Claude", content="hi")
    assert not err
    token = pat(client, user_h)
    text, err = call(mcp_client, token, "create_note", title="By token", content="hi")
    assert not err
    since = "2000-01-01T00:00:00Z"
    notes = {n["title"]: n for n in client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]}
    assert notes["By Claude"]["created_by_app"] == "Claude"
    assert notes["By token"]["created_by_app"] and "access token" not in notes["By token"]["created_by_app"]
    # set once: user edits through the REST API can't change or clear it
    nid = notes["By Claude"]["id"]
    r = client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "Edited", "created_by_app": None}).get_json()
    assert r["created_by_app"] == "Claude"
    mine = client.put(f"/api/notes/{_uuid.uuid4()}", headers=user_h, json={"title": "Mine", "created_by_app": "x"}).get_json()
    assert mine["created_by_app"] is None
