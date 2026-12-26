"""Connecting an AI app: which labels it may see is settled on the consent page, before it gets a token. And what the
web app needs to say what the app did."""
import json
import pathlib
from urllib.parse import parse_qs, urlparse

import pytest

from app import oauth
from app.modules import CORE_TOOLS, TOOL_MODULE

from .test_mcp import call, exchange, mcp_client, new_note, pat, pkce, register_client  # noqa: F401
from .test_mcp_cards import cards, tools  # noqa: F401

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
NOTHING = object()


def ask(client, h, client_id, redirect=CLAUDE, scope="notes:read notes:write offline_access"):
    """An app sends the person to the consent page: (what the page shows, the request, the app's PKCE secret)."""
    verifier, challenge = pkce()
    r = client.get("/oauth/authorize", query_string={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge,
        "code_challenge_method": "S256", "scope": scope})
    request = parse_qs(urlparse(r.headers["Location"]).query)["request"][0]
    info = client.get("/api/oauth/request", headers=h, query_string={"request": request})
    assert info.status_code == 200, info.get_json()
    return info.get_json(), request, verifier


def allow(client, h, request, label_limit=NOTHING, scopes=("notes:read", "notes:write")):
    body = {"request": request, "approve": True, "enable_ai": True, "scopes": list(scopes)}
    if label_limit is not NOTHING:
        body["label_limit"] = label_limit
    return client.post("/api/oauth/consent", headers=h, json=body)


def connect(client, h, client_id, label_limit=NOTHING, redirect=CLAUDE):
    _, request, verifier = ask(client, h, client_id, redirect)
    r = allow(client, h, request, label_limit)
    assert r.status_code == 200, r.get_json()
    code = parse_qs(urlparse(r.get_json()["redirect_url"]).query)["code"][0]
    return exchange(client, client_id, code, verifier, redirect).get_json()["access_token"]


def apps(client, h):
    return client.get("/api/mcp/apps", headers=h).get_json()["apps"]


def test_limited_from_the_first_call(client, user_h, mcp_client):  # noqa: F811
    new_note(client, user_h, title="Plan", content="goals", tags=["Work/2027"])
    new_note(client, user_h, title="Diary", content="goals", tags=["Private"])
    cid = register_client(client)
    assert ask(client, user_h, cid)[0]["label_limit"] is None
    token = connect(client, user_h, cid, [" work ", "Work", "仕事"])
    assert apps(client, user_h)[0]["label_limit"] == ["work", "仕事"]
    text, err = call(mcp_client, token, "search_notes", query="goals")
    assert not err and "Plan" in text and "Diary" not in text


def test_connecting_again(client, user_h, mcp_client):  # noqa: F811
    cid = register_client(client)
    connect(client, user_h, cid, ["Work"])
    # The page is filled in with what the connection has, and can change it.
    assert ask(client, user_h, cid)[0]["label_limit"] == ["Work"]
    connect(client, user_h, cid, ["Work", "Trips"])
    assert [a["label_limit"] for a in apps(client, user_h)] == [["Work", "Trips"]]
    # A web app from before this question leaves the limit as it is.
    connect(client, user_h, cid)
    assert [a["label_limit"] for a in apps(client, user_h)] == [["Work", "Trips"]]
    connect(client, user_h, cid, None)
    assert [a["label_limit"] for a in apps(client, user_h)] == [None]


def test_an_app_that_was_here_before(client, admin_h, user_h):
    cid = register_client(client)
    connect(client, user_h, cid, ["Work"])
    client.delete(f"/api/mcp/grants/{apps(client, user_h)[0]['id']}", headers=user_h)
    assert ask(client, user_h, cid)[0]["label_limit"] == ["Work"]  # disconnected, connected again
    again = register_client(client)  # Claude registers anew each time
    assert ask(client, user_h, again)[0]["label_limit"] == ["Work"]
    connect(client, user_h, again)
    assert apps(client, user_h)[0]["label_limit"] is None  # filling the page in is all it does
    # Nor is it taken for the app when only the name, or only the address, is the same, or for someone else.
    other = "https://chat.example/callback"
    assert ask(client, user_h, register_client(client, other), other)[0]["label_limit"] is None
    assert ask(client, user_h, register_client(client, name="Other"))[0]["label_limit"] is None
    assert ask(client, admin_h, cid)[0]["label_limit"] is None


def test_the_switches_are_as_they_were(client, user_h):
    every = "notes:read notes:write notes:trash notes:share offline_access"

    def on(cid, scope=every):
        return [s["scope"] for s in ask(client, user_h, cid, scope=scope)[0]["scopes"] if s["default"]]
    cid = register_client(client)
    assert on(cid) == ["notes:read", "notes:write"]  # new: the usual ones
    for allowed in (["notes:read"], ["notes:read", "notes:write", "notes:trash"]):
        assert allow(client, user_h, ask(client, user_h, cid, scope=every)[1], scopes=allowed).status_code == 200
        assert on(cid) == on(register_client(client)) == allowed  # also when it registers anew
    assert on(cid, "notes:read notes:write") == ["notes:read", "notes:write"]  # never more than it asks for
    assert on(register_client(client, name="Other")) == ["notes:read", "notes:write"]


@pytest.mark.parametrize("limit", [[], [" ", ""], "Work", [1], [f"l{i}" for i in range(21)]])
def test_a_limit_that_says_nothing_is_refused(client, user_h, limit):
    """Never "no limit" instead: the app would see everything."""
    cid = register_client(client)
    _, request, _ = ask(client, user_h, cid)
    assert allow(client, user_h, request, limit).status_code == 400
    assert apps(client, user_h) == []
    r = client.post("/api/mcp/tokens", headers=user_h, json={"name": "t", "days": 30, "label_limit": limit})
    assert r.status_code == 400 and client.get("/api/mcp/tokens", headers=user_h).get_json()["tokens"] == []
    connect(client, user_h, cid, ["Work"])
    r = client.patch(f"/api/mcp/grants/{apps(client, user_h)[0]['id']}", headers=user_h, json={"label_limit": limit})
    assert r.status_code == 400 and apps(client, user_h)[0]["label_limit"] == ["Work"]


def test_app_names_are_one_plain_line(app, client, user_h, monkeypatch):
    for sent, shown in (("\u202eedualC\u202c", "edualC"), (" Notes \n helper\t", "Notes helper"), ("\u2067", "Unnamed app"),
                        ("مساعد 👨‍👩‍👧", "مساعد 👨‍👩‍👧"), ("a" * 200, "a" * 120), ("half \ud83d", "half \ufffd"),
                        # Nothing to see: blank letters, joiners, a lone accent or control character.
                        ("\u3164", "Unnamed app"), ("\u200b\u2060 \u2800", "Unnamed app"), ("\x07\u034f", "Unnamed app"),
                        ("می‌خواهم", "می‌خواهم"), ("メモ", "メモ"), ("❤️", "❤️")):
        assert ask(client, user_h, register_client(client, name=sent))[0]["client_name"] == shown
    url = "https://claude.ai/oauth/mcp-client-metadata"
    monkeypatch.setattr(oauth, "fetch_cimd", lambda u: {"client_id": url, "client_name": "\u202e \ud83d",
                                                        "redirect_uris": [CLAUDE]})
    assert ask(client, user_h, url)[0]["client_name"] == "\ufffd"


def test_every_tool_has_a_name_people_can_read(client, admin_h, cards):  # noqa: F811
    """Settings › AI apps says what an app did by the tool's name: "Read a note", in the person's language. A new tool
    needs a text in Notes-frontend, TOOL_TEXT in src/components/aiActivity.js, and its name in ai_tools.json, here and in
    src/components (a test there compares the two)."""
    live = set(tools(cards, pat(client, admin_h)))  # an admin gets the cards' own actions too
    assert {"search_notes", "ui_open_note"} <= live
    named = json.loads((pathlib.Path(__file__).parent / "ai_tools.json").read_text())
    assert (live | set(TOOL_MODULE) | CORE_TOOLS) - set(named) == set()
