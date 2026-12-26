"""The MCP server never keeps a request open and reads nothing big before the sign-in."""


from .test_mcp import HDR, mcp_client, pat, rpc  # noqa: F401 (a fixture)

MODERN = "2026-07-28"


def modern(token, method):
    """A request as clients of the 2026-07-28 protocol send it."""
    return {
        "json": {"jsonrpc": "2.0", "id": 1, "method": method, "params": {
            "_meta": {"io.modelcontextprotocol/protocolVersion": MODERN,
                      "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                      "io.modelcontextprotocol/clientCapabilities": {}},
            **({"notifications": {"toolsListChanged": True}} if "listen" in method else {})}},
        "headers": {**HDR, "MCP-Protocol-Version": MODERN, "Mcp-Method": method, "Authorization": f"Bearer {token}"},
    }


def test_only_post(client, user_h, mcp_client):  # noqa: F811
    h = {**HDR, "Authorization": f"Bearer {pat(client, user_h)}"}
    for method in ("GET", "HEAD", "DELETE"):
        r = mcp_client.request(method, "/mcp", headers=h)
        assert r.status_code == 405 and r.headers["Allow"] == "POST"
    assert mcp_client.options("/mcp", headers=h).status_code != 200
    assert mcp_client.get("/healthz").status_code == 200


def test_subscriptions_are_refused_at_once(client, user_h, mcp_client):  # noqa: F811
    token = pat(client, user_h)
    r = mcp_client.post("/mcp", **modern(token, "subscriptions/listen"))
    assert r.status_code == 404 and r.json()["error"]["code"] == -32601
    # Clients of older protocols too, and nobody is told that a list could change.
    assert rpc(mcp_client, token, "subscriptions/listen").json()["error"]["code"] == -32601
    r = mcp_client.post("/mcp", **modern(token, "server/discover"))
    assert r.status_code == 200, r.text
    caps = r.json()["result"]["capabilities"]
    assert "tools" in caps and not any(v.get("listChanged") for v in caps.values() if isinstance(v, dict))
    r = mcp_client.post("/mcp", **modern(token, "tools/list"))
    assert r.status_code == 200 and r.json()["result"]["tools"]


def test_body_is_read_after_the_sign_in(app, client, user_h, mcp_client):  # noqa: F811
    """Without a good token the body isn't even asked for; with one it is limited."""
    from app.mcp_proxy import MAX_BODY

    async def send(token, chunk, chunks):
        read, out = [0], []

        async def receive():
            read[0] += 1
            return {"type": "http.request", "body": chunk, "more_body": read[0] < chunks}

        async def answer(message):
            out.append(message)
        head = [(k.lower().encode(), v.encode()) for k, v in {**HDR, "Host": "notes-mcp.cat2.link",
                                                             "Content-Type": "application/json",
                                                             "Authorization": f"Bearer {token}"}.items()]
        await mcp_client.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                              "scheme": "https", "path": "/mcp", "raw_path": b"/mcp", "query_string": b"",
                              "headers": head, "client": ("192.0.2.1", 1), "server": ("x", 443)}, receive, answer)
        return out[0]["status"], read[0]
    mb = b" " * (1024 * 1024)
    status, reads = mcp_client.portal.call(send, "nta_made-up", mb, 200)
    assert status == 401 and reads <= 1
    status, reads = mcp_client.portal.call(send, pat(client, user_h), mb, 200)
    assert status == 413 and reads == MAX_BODY // len(mb) + 1


def test_a_big_picture_fits(client, user_h, mcp_client):  # noqa: F811
    import base64
    import io
    import os

    from PIL import Image

    buf = io.BytesIO()
    Image.frombytes("RGB", (1300, 1300), os.urandom(1300 * 1300 * 3)).save(buf, "PNG")
    assert buf.tell() > 5_000_000  # over 4 MB, the SDK's own limit for a request
    r = rpc(mcp_client, pat(client, user_h), "tools/call",
            {"name": "upload_image", "arguments": {"data_base64": base64.b64encode(buf.getvalue()).decode()}})
    assert r.status_code == 200 and "Uploaded" in r.json()["result"]["content"][0]["text"], r.text[:300]
