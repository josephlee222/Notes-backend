"""CSP violation reports, private text kept out of the admin activity feed, and resized copies removed
with their owner's account."""
import json
import logging
import os

from tests.test_perf import _upload


def test_csp_report_old_format_is_logged_without_paths(client, caplog):
    body = {"csp-report": {"document-uri": "https://notes.example/notes/abc?x=1",
                           "violated-directive": "script-src-elem",
                           "effective-directive": "script-src-elem",
                           "blocked-uri": "https://evil.example/path/x.js?token=1"}}
    with caplog.at_level(logging.WARNING):
        r = client.post("/api/csp-report", data=json.dumps(body), content_type="application/csp-report")
    assert r.status_code == 204
    line = next(m for m in caplog.messages if m.startswith("csp-violation"))
    assert "directive=script-src-elem" in line and "blocked=https://evil.example " in line
    assert "page=/notes/abc" in line and "token" not in line and "x=1" not in line


def test_csp_report_reporting_api_format(client, caplog):
    body = [{"type": "csp-violation", "body": {"documentURL": "https://notes.example/",
                                                 "effectiveDirective": "img-src", "blockedURL": "inline"}}]
    with caplog.at_level(logging.WARNING):
        r = client.post("/api/csp-report", data=json.dumps(body), content_type="application/reports+json")
    assert r.status_code == 204
    assert any("directive=img-src blocked=inline page=/" in m for m in caplog.messages)


def test_csp_report_rejects_bad_and_big_bodies_and_rate_limits(client):
    from app import csp
    csp._hits.clear()
    assert client.post("/api/csp-report", data="{nope", content_type="application/json").status_code == 400
    big = json.dumps({"csp-report": {"blocked-uri": "x" * 20_000}})
    assert client.post("/api/csp-report", data=big, content_type="application/json").status_code == 413
    codes = [client.post("/api/csp-report", data="{}", content_type="application/json").status_code
             for _ in range(csp.PER_MINUTE + 2)]
    assert 429 in codes and codes.count(204) <= csp.PER_MINUTE
    csp._hits.clear()


def test_admin_activity_hides_note_titles_and_file_names(client, admin_h, user_h):
    n = client.post("/api/notes", headers=user_h, json={"title": "Secret plans", "content": "x"}).get_json()
    client.delete(f"/api/notes/{n['id']}", headers=user_h)
    _upload(client, user_h, size=(8, 8), name="passport-scan.png")
    feed = client.get("/api/admin/activity?limit=50", headers=admin_h).get_json()["activity"]
    text = json.dumps(feed)
    assert "Secret plans" not in text and "passport-scan" not in text
    details = {e["type"]: e["detail"] for e in feed}
    assert details["note_created"] == "Note created"
    assert details["note_deleted"] == "Note moved to trash"
    assert details["upload"] == "File uploaded"


def test_deleting_a_user_removes_resized_copies(app, client, admin_h, user_h):
    img = _upload(client, user_h)
    thumbs = os.path.join(app.config["UPLOAD_FOLDER"], "thumbs")
    assert [f for f in os.listdir(thumbs) if f.startswith(img["id"])]
    uid = client.get("/api/auth/me", headers=user_h).get_json()
    uid = uid.get("id") or uid["user"]["id"]
    assert client.delete(f"/api/admin/users/{uid}", headers=admin_h).status_code == 200
    assert not [f for f in os.listdir(thumbs) if f.startswith(img["id"])]
    assert not os.path.exists(os.path.join(app.config["UPLOAD_FOLDER"], img["filename"]))
