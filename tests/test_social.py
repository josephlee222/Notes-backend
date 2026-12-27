import uuid

from app.extensions import db
from app.models import Note, prefetch_notes
from app.social import build_graph

from .acting import as_person
from .conftest import login


def _reg(client, name):
    r = client.post("/api/auth/register", json={"username": name, "password": "secret1"})
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


def _note(client, h, **kw):
    r = client.put(f"/api/notes/{uuid.uuid4()}", headers=h, json=kw)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_graph(client, user_h):
    a = _note(client, user_h, title="Alpha", content="see [[Beta]] and [[gamma]] and [[Missing]]", tags=["proj"])
    b = _note(client, user_h, title="Beta", content=f"back to [[{a['id']}|alpha]] and [[Beta]]", tags=["proj"])
    c = _note(client, user_h, title="Gamma", content="[[Alpha]] [[Alpha]]")
    _note(client, user_h, title="Secret", content="[[Alpha]]", encrypted="x")
    _note(client, user_h, title="Old", content="[[Alpha]]", archived=True)

    def graph(**q):
        shown, edges, unresolved, links_out, links_in = as_person(client, user_h, lambda user: build_graph(user, **q))
        return ({n.title for n in shown}, {(e["source"], e["target"]) for e in edges}, unresolved,
                (links_out[a["id"]], links_in[a["id"]]))

    links = {(a["id"], b["id"]), (a["id"], c["id"]), (b["id"], a["id"]), (c["id"], a["id"])}
    assert graph() == ({"Alpha", "Beta", "Gamma"}, links, [{"source": a["id"], "title": "Missing"}], (2, 2))
    titles, links, *_ = graph(label="proj")
    assert len(titles) == len(links) == 2
    assert len(graph(include_archived=True)[0]) == 4


def test_public_notebooks(app, client, user_h):
    pub = _note(client, user_h, title="Pad thai", content="# Pad thai\n![x](/uploads/a.png) Rice noodles **fried**",
                tags=["Recipes/Asian"])
    _note(client, user_h, title="Top", content="Soup", tags=["recipes"])
    locked = _note(client, user_h, title="Locked", content="x", tags=["Recipes"], locked=True)
    _note(client, user_h, title="Enc", content="", tags=["Recipes"], encrypted="c")
    _note(client, user_h, title="Arch", content="x", tags=["Recipes"], archived=True)
    _note(client, user_h, title="Other", content="x", tags=["Work"])
    gone = _note(client, user_h, title="Gone", content="x", tags=["Recipes"])
    client.delete(f"/api/notes/{gone['id']}", headers=user_h)

    r = client.post("/api/notebooks", headers=user_h, json={"label": "Recipes", "description": "Food"})
    assert r.status_code == 201
    nb = r.get_json()
    assert nb["slug"] == "recipes" and nb["url"].endswith("/u/alice/recipes") and nb["note_count"] == 2
    assert client.post("/api/notebooks", headers=user_h, json={"label": "recipes"}).status_code == 409
    assert client.post("/api/notebooks", headers=user_h, json={"label": "Recipes/Asian"}).get_json()["slug"] == "recipes-asian"
    assert client.post("/api/notebooks", headers=user_h, json={"label": "x", "slug": "Bad Slug!"}).status_code == 400

    # public, no auth, case-insensitive username
    p = client.get("/api/public/u/ALICE").get_json()
    assert p["user"]["username"] == "alice" and len(p["notebooks"]) == 2 and "id" not in p["notebooks"][0]
    r = client.get("/api/public/u/alice/recipes", headers={"Origin": "https://example.com"})
    assert r.headers["Access-Control-Allow-Origin"] in ("*", "https://example.com") and "max-age=60" in r.headers["Cache-Control"]
    listing = r.get_json()
    assert {n["title"] for n in listing["notes"]} == {"Pad thai", "Top"}
    pt = next(n for n in listing["notes"] if n["title"] == "Pad thai")
    assert pt["excerpt"] == "Pad thai Rice noodles fried" and "content" not in pt
    full = client.get(f"/api/public/u/alice/recipes/notes/{pub['id']}").get_json()
    assert full["note"]["content"].startswith("# Pad thai")
    assert client.get(f"/api/public/u/alice/recipes/notes/{locked['id']}").status_code == 404
    assert client.get("/api/public/u/alice/nope").status_code == 404
    assert client.get("/api/public/u/nobody").status_code == 404

    # rename slug, then unpublish
    client.patch(f"/api/notebooks/{nb['id']}", headers=user_h, json={"slug": "food", "title": "My food"})
    assert client.get("/api/public/u/alice/recipes").status_code == 404
    assert client.get("/api/public/u/alice/food").get_json()["notebook"]["title"] == "My food"
    bob_h = _reg(client, "bob")
    assert client.delete(f"/api/notebooks/{nb['id']}", headers=bob_h).status_code == 404
    assert client.delete(f"/api/notebooks/{nb['id']}", headers=user_h).status_code == 200
    assert client.get("/api/public/u/alice/food").status_code == 404
    assert len(client.get("/api/notebooks", headers=user_h).get_json()["notebooks"]) == 1


def test_public_rate_limit(app, client, user_h):
    from app import social
    social._hits.clear()
    app.config["PUBLIC_MAX_PER_MINUTE"] = 3
    ip = {"CF-Connecting-IP": "203.0.113.50"}
    for _ in range(3):
        assert client.get("/api/public/u/alice", headers=ip).status_code == 200
    r = client.get("/api/public/u/alice", headers=ip)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert client.get("/api/public/u/alice", headers={"CF-Connecting-IP": "203.0.113.51"}).status_code == 200
    social._hits.clear()


def test_comments(client, user_h):
    bob_h, carol_h, dan_h = _reg(client, "bob"), _reg(client, "carol"), _reg(client, "dan")
    n = _note(client, user_h, title="Plan", content="text")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "carol", "permission": "view"})
    since = client.get("/api/notes", headers=bob_h).get_json()["server_time"]

    r = client.post(f"/api/notes/{n['id']}/comments", headers=carol_h, json={"body": " Looks good ", "anchor": "text"})
    assert r.status_code == 201
    c1 = r.get_json()
    assert c1["body"] == "Looks good" and c1["mine"] and c1["can_edit"] and not c1["can_resolve"]
    assert client.post(f"/api/notes/{n['id']}/comments", headers=dan_h, json={"body": "hi"}).status_code == 404
    assert client.post(f"/api/notes/{n['id']}/comments", headers=bob_h, json={"body": "  "}).status_code == 400
    c2 = client.post(f"/api/notes/{n['id']}/comments", headers=bob_h, json={"body": "Agreed"}).get_json()

    # note bumped for sync and carries comment_count; text unchanged
    changed = client.get(f"/api/notes?since={since}", headers=bob_h).get_json()["notes"]
    assert changed[0]["comment_count"] == 2 and changed[0]["content"] == "text"

    owner_view = client.get(f"/api/notes/{n['id']}/comments", headers=user_h).get_json()["comments"]
    assert [c["body"] for c in owner_view] == ["Looks good", "Agreed"]
    assert owner_view[0]["can_delete"] and not owner_view[0]["can_edit"] and owner_view[0]["can_resolve"]

    assert client.patch(f"/api/notes/{n['id']}/comments/{c1['id']}", headers=bob_h, json={"body": "x"}).status_code == 403
    assert client.patch(f"/api/notes/{n['id']}/comments/{c1['id']}", headers=carol_h, json={"resolved": True}).status_code == 403
    assert client.patch(f"/api/notes/{n['id']}/comments/{c1['id']}", headers=bob_h, json={"resolved": True}).get_json()["resolved"]
    assert client.patch(f"/api/notes/{n['id']}/comments/{c1['id']}", headers=carol_h, json={"body": "Edited"}).get_json()["body"] == "Edited"
    t = client.get(f"/api/notes/{n['id']}/comments", headers=user_h).get_json()["server_time"]
    assert client.get(f"/api/notes/{n['id']}/comments?since={t}", headers=user_h).get_json()["comments"] == []

    assert client.delete(f"/api/notes/{n['id']}/comments/{c2['id']}", headers=carol_h).status_code == 403
    assert client.delete(f"/api/notes/{n['id']}/comments/{c2['id']}", headers=user_h).status_code == 200
    tomb = client.get(f"/api/notes/{n['id']}/comments?since={t}", headers=user_h).get_json()["comments"]
    assert [(c["id"], c["deleted"], c["body"]) for c in tomb] == [(c2["id"], True, "")]
    assert [c["id"] for c in client.get(f"/api/notes/{n['id']}/comments", headers=user_h).get_json()["comments"]] == [c1["id"]]
    assert client.delete(f"/api/notes/{n['id']}/comments/{c2['id']}", headers=user_h).status_code == 404
    assert client.delete(f"/api/notes/{n['id']}/comments/{c1['id']}", headers=carol_h).status_code == 200
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["comment_count"] == 0

    enc = _note(client, user_h, title="", content="", encrypted="c")
    assert client.post(f"/api/notes/{enc['id']}/comments", headers=user_h, json={"body": "x"}).status_code == 409


def test_only_open_comments_are_counted(app, client, user_h):
    from app.note_rows import note_dicts
    bob_h = _reg(client, "bob")
    n = _note(client, user_h, title="Plan", content="text")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    url = f"/api/notes/{n['id']}/comments"
    first = client.post(url, headers=bob_h, json={"body": "one"}).get_json()["id"]
    client.post(url, headers=bob_h, json={"body": "two"})

    def counts(note):
        return note["comment_count"], note["comment_total"]

    def synced(change):
        """What the owner's other devices hear of the note after change()."""
        since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
        assert change().status_code == 200
        return [counts(x) for x in client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]]

    assert counts(client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()) == (2, 2)
    assert synced(lambda: client.patch(f"{url}/{first}", headers=bob_h, json={"resolved": True})) == [(1, 2)]
    # said again, or a word changed: nothing to count anew
    assert synced(lambda: client.patch(f"{url}/{first}", headers=bob_h, json={"resolved": True})) == []
    assert synced(lambda: client.patch(f"{url}/{first}", headers=bob_h, json={"body": "one!"})) == []
    # the same number wherever a note comes from
    assert counts(client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()) == (1, 2)
    with app.app_context():
        assert counts(note_dicts(Note.query.filter_by(id=n["id"]), None)[0]) == (1, 2)
        assert counts(prefetch_notes([db.session.get(Note, n["id"])], None)[0].to_dict()) == (1, 2)
    assert synced(lambda: client.patch(f"{url}/{first}", headers=bob_h, json={"resolved": False})) == [(2, 2)]
    assert synced(lambda: client.delete(f"{url}/{first}", headers=bob_h)) == [(1, 1)]


def test_resolving_for_an_ai_app_is_synced_too(app, client, user_h):
    from app.services import notes as svc
    n = _note(client, user_h, title="Plan", content="text")
    c = client.post(f"/api/notes/{n['id']}/comments", headers=user_h, json={"body": "one"}).get_json()
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    with app.app_context():
        note = db.session.get(Note, n["id"])
        svc.set_comment_resolved(note.user, note, c["id"], True)
    assert [x["comment_count"] for x in client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"]] == [0]


def test_public_preview_and_og(app, client, user_h):
    from app import social
    social._hits.clear()
    long = "\n".join(f"- [ ] item {i}" for i in range(30))
    n = _note(client, user_h, title='Pad "thai" <b>', content=f"![p](/uploads/abc.png)\nNoodles & sauce\n{long}",
              tags=["Recipes"])
    nb = client.post("/api/notebooks", headers=user_h, json={"label": "Recipes", "description": ""}).get_json()
    listing = client.get("/api/public/u/alice/recipes").get_json()
    prev = listing["notes"][0]["preview"]
    assert prev.startswith("\nNoodles & sauce\n- [ ] item 0") and len(prev.splitlines()) == 10

    r = client.get("/api/public/og/u/alice")
    assert r.status_code == 200 and r.mimetype == "text/html"
    assert "<title>alice · Cloud Notepad</title>" in r.text and 'og:description" content="Recipes"' in r.text
    r = client.get("/api/public/og/u/alice/recipes").text
    assert "<title>Recipes · alice</title>" in r and 'og:type" content="website"' in r
    assert 'og:description" content="Pad &quot;thai&quot; &lt;b&gt;"' in r  # (no description of its own: its notes)
    assert f'<link rel="canonical" href="{app.config["FRONTEND_URL"]}/u/alice/recipes">' in r
    r = client.get(f"/api/public/og/u/alice/recipes/{n['id']}").text
    assert "<title>Pad &quot;thai&quot; &lt;b&gt;</title>" in r and "<b>" not in r
    assert 'og:type" content="article"' in r and "summary_large_image" in r
    assert 'og:image" content="http' in r and "/uploads/abc.png" in r
    assert "Noodles &amp; sauce" in r
    assert f'og:url" content="{app.config["FRONTEND_URL"]}/u/alice/recipes/{n["id"]}"' in r
    assert client.get(f"/api/public/og/u/alice/recipes/notes/{n['id']}").status_code == 200
    nf = client.get("/api/public/og/u/alice/nope")
    assert nf.status_code == 404 and nf.mimetype == "text/html" and "<title>Cloud Notepad</title>" in nf.text
    assert "description" not in nf.text
    assert client.get(f"/api/public/og/u/alice/recipes/{uuid.uuid4()}").status_code == 404
    untitled = _note(client, user_h, title="", content="", tags=["Recipes"])
    assert "<title>Recipes · alice</title>" in client.get(f"/api/public/og/u/alice/recipes/{untitled['id']}").text
    client.delete(f"/api/notebooks/{nb['id']}", headers=user_h)
    social._hits.clear()


def test_search_engines_may_be_asked_to_stay_away(app, client, user_h):
    client.post("/api/notebooks", headers=user_h, json={"label": "Trips"})
    pages = ["/api/public/u/alice", "/api/public/u/alice/trips", "/api/public/og/u/alice", "/api/public/og/u/alice/trips"]
    assert [client.get(p).headers.get("X-Robots-Tag") for p in pages] == ["all", "all", None, None]
    app.config["PUBLIC_NOINDEX"] = True
    assert [client.get(p).headers.get("X-Robots-Tag") for p in pages] == ["noindex"] * 4


def test_og_has_separate_generous_limit(app, client, user_h):
    from app import social
    social._hits.clear()
    app.config.update(PUBLIC_MAX_PER_MINUTE=2, OG_MAX_PER_MINUTE=5)
    ip = {"CF-Connecting-IP": "203.0.113.77"}
    for _ in range(2):
        client.get("/api/public/u/alice", headers=ip)
    assert client.get("/api/public/u/alice", headers=ip).status_code == 429
    for _ in range(5):
        assert client.get("/api/public/og/u/alice", headers=ip).status_code == 200
    assert client.get("/api/public/og/u/alice", headers=ip).status_code == 429
    social._hits.clear()


def test_public_profile_chapters(client, user_h):
    from app import social
    social._hits.clear()
    for tags in (["travel/Japan 2027/Tokyo"], ["Travel/japan 2027/Kyoto"], ["travel/Packing"], ["travel"],
                 ["travel/Day 10"], ["travel/day 2"], ["work/x"]):
        _note(client, user_h, title="n", content="x", tags=tags)
    _note(client, user_h, title="locked", content="x", tags=["travel/Secret"], locked=True)
    client.post("/api/notebooks", headers=user_h, json={"label": "travel"})
    client.post("/api/notebooks", headers=user_h, json={"label": "work/x"})
    nbs = {nb["label"]: nb for nb in client.get("/api/public/u/alice").get_json()["notebooks"]}
    assert nbs["travel"]["chapters"] == ["day 2", "Day 10", "Japan 2027", "Packing"]
    assert nbs["work/x"]["chapters"] == []
    assert len(social.chapters("a", [type("N", (), {"tags": [f"a/c{i}" for i in range(20)]})()])) == 8
    social._hits.clear()
