"""Labels: found and compared in every language, what else names one, and whose labels count."""
import json

import pytest

from app import labels
from app.extensions import db
from app.models import McpGrant, Note, Notebook, User
from app.search_index import ensure_search_index
from app.services import notes as svc

from .test_mcp import call as tool, mcp_client  # noqa: F401 (a fixture)
from .test_social import _note, _reg

# label, the same label with other letters in upper case, one that only looks alike, a part of it to search for
LABELS = [
    ("Work", "WORK", "Works", "wor"),
    ("旅行", "旅行", "旅", "旅行"),
    ("仕事/会議", "仕事/会議", "仕事/会", "会議"),
    ("食谱", "食谱", "食", "谱"),
    ("Études", "éTUDES", "Etudes", "étu"),
    ("Straße", "straße", "Strasse", "aß"),
    ("Ärzte", "äRZTE", "Arzte", "ä"),
    ("Книги", "книги", "Книг", "книг"),
    ("İstanbul", "i̇stanbul", "Istanbul", "İ"),
    ("🌱 Garten", "🌱 GARTEN", "Garten", "🌱"),
    ("100%_x", "100%_X", "100abx", "0%_"),
    ('a"b', 'A"B', "a", '"b'),
    ("back\\slash", "BACK\\slash", "back/slash", "k\\s"),
    ("a, b", "A, B", "b", "a, b"),
]


def titles(client, h, **query):
    r = client.get("/api/notes", query_string=query, headers=h)
    assert r.status_code == 200
    return sorted(n["title"] for n in r.get_json()["notes"])


@pytest.fixture
def token(client):
    """token(headers, limit) -> an access token for AI apps, limited to these labels."""
    def make(h, limit=None, scopes=("notes:read", "notes:write", "notes:share")):
        r = client.post("/api/mcp/tokens", headers=h, json={"name": "Claude", "scopes": list(scopes), "days": 30,
                                                            "label_limit": limit})
        assert r.status_code == 201, r.get_json()
        return r.get_json()["token"]
    return make


def user(name="alice"):
    return User.query.filter_by(username=name).one()


@pytest.fixture
def public():
    """public(client, path) -> what anyone sees at /api/public/u/<path>."""
    from app import social

    def get(client, path):
        social._hits.clear()
        r = client.get("/api/public/u/" + path)
        assert r.status_code == 200, r.get_json()
        return r.get_json()
    return get


@pytest.mark.parametrize("label, other_case, alike, part", LABELS)
@pytest.mark.parametrize("indexed", [True, False])
def test_every_label_is_found(app, client, user_h, public, label, other_case, alike, part, indexed):
    if indexed:
        with app.app_context():
            ensure_search_index()
    _note(client, user_h, title="it", content="x", tags=["Zz", label])
    _note(client, user_h, title="under", content="x", tags=[label + "/Más"])
    _note(client, user_h, title="alike", content="x", tags=[alike, "x" + label, 'x"' + label])
    both = ["it", "under"]
    for name in (label, other_case):
        assert titles(client, user_h, tag=name) == both and titles(client, user_h, folder=name) == both
        with app.app_context():
            for args in ({"label": name}, {"within_labels": ["nothing", name]}):
                found, total = svc.search(user(), **args)
                assert sorted(n.title for n in found) == both and total == 2
            assert svc.search(user(), within_labels=[name], text="zz")[1] == 1
            assert [n.title for n in Note.query.order_by(Note.title) if svc.in_labels(n, [name], user())] == both
    assert titles(client, user_h, tag=label + "/mÁS") == ["under"]
    if " " not in part:
        large = part.upper().replace("SS", "ß")
        assert "it" in titles(client, user_h, q=part) and "it" in titles(client, user_h, q=large + " zz")
    nb = client.post("/api/notebooks", headers=user_h, json={"label": other_case})
    assert nb.status_code == 201 and nb.get_json()["note_count"] == 2, nb.get_json()
    page = public(client, "alice/" + nb.get_json()["slug"])
    assert sorted(n["title"] for n in page["notes"]) == both
    assert sorted(t for n in page["notes"] for t in n["tags"]) == [label, label + "/Más"]
    assert public(client, "alice")["notebooks"][0]["chapters"] == ["Más"]

    r = client.post("/api/tags/rename", headers=user_h, json={"from": other_case, "to": "新しい"}).get_json()
    assert r == {"updated": 2, "merged": 0, "notebooks": 1, "apps": 0}
    assert titles(client, user_h, tag="新しい") == both and titles(client, user_h, tag=label) == []
    assert titles(client, user_h, tag="新しい/más") == ["under"]
    assert client.delete("/api/tags/新しい?recursive=true", headers=user_h).get_json() == {"updated": 2}
    assert titles(client, user_h, tag="新しい") == []


def test_a_word_in_the_code_of_a_label_finds_nothing(client, user_h):
    _note(client, user_h, title="n", content="x", tags=["家のこと"])  # was stored as \\u5bb6\\u306e...
    assert titles(client, user_h, q="30") == titles(client, user_h, q="u5bb6") == []


def test_exact_label_for_modules_that_ask_for_it(app, client, user_h):
    _note(client, user_h, title="it", content="x", tags=["Études"])
    _note(client, user_h, title="under", content="x", tags=["Études/2026"])
    with app.app_context():
        assert [n.title for n in svc.search(user(), label="études", nested=False)[0]] == ["it"]


def test_titles_in_every_language(app, client, user_h):
    _note(client, user_h, title="Über uns", content="x")
    _note(client, user_h, title="Links", content="see [[ÜBER UNS]] and [[C:\\new]]")
    path = _note(client, user_h, title="C:\\new", content="x")
    assert client.get("/api/notes/resolve?title=über uns", headers=user_h).get_json()["title"] == "Über uns"
    with app.app_context():
        assert [n.title for n in svc.search(user(), title="über")[0]] == ["Über uns"]
        assert [n.title for n in svc.search(user(), title="c:\\")[0]] == ["C:\\new"]
        for title in ("Über uns", "C:\\new"):
            assert [n.title for n in svc.backlinks(user(), Note.query.filter_by(title=title).one())] == ["Links"]
    assert client.get(f"/api/notes/{path['id']}/backlinks", headers=user_h).get_json()["notes"][0]["title"] == "Links"


def test_half_an_emoji_in_a_label(app, client, user_h):
    from app.notes import clean_tags
    r = client.put("/api/notes/7f3b7c1e-1111-4222-8333-444455556666", headers=user_h,
                   data='{"title": "t", "tags": ["a\\ud83d", "\\ud83c\\udf31"]}', content_type="application/json")
    assert r.status_code == 201 and r.get_json()["tags"] == ["a\ufffd", "🌱"]
    assert clean_tags(["a\ud83d"]) == ["a\ufffd"]  # an imported file or an AI app
    with app.app_context():
        svc.create(user(), {"title": "t", "tags": ["b\udc00"]})


def test_a_label_moves_by_its_parts():
    assert labels.moved("İstanbul/Kadıköy", "i̇stanbul", "Ist") == "Ist/Kadıköy"  # İ is two characters in lower case
    assert labels.moved("Work/Work/x", "work", "a/b") == "a/b/Work/x"
    assert labels.moved("Workshop", "Work", "Job") == "Workshop"


# ---- web addresses and names --------------------------------------------------

def test_publishing_never_clashes_by_itself(client, user_h):
    def publish(label, **more):
        return client.post("/api/notebooks", headers=user_h, json={"label": label, **more})
    slugs = [publish(label).get_json()["slug"] for label in
             ("仕事", "食谱", "Café", "CAFÉ!", "Straße/Ä b", "Smørrebrød", "İzmir", "旅行 2026", "あ" * 200)]
    assert slugs == ["notebook", "notebook-2", "cafe", "cafe-2", "strasse-a-b", "smorrebrod", "izmir", "2026", "notebook-3"]
    assert len(client.get("/api/notebooks", headers=user_h).get_json()["notebooks"][0]["label"]) == 200
    assert publish("a" * 90).get_json()["slug"] == "a" * 80
    assert len(publish("a" * 90 + "b").get_json()["slug"]) < 80
    # The same label again, or an address somebody chose, is a mistake to tell them about.
    for r in (publish("食谱"), publish("cafe", slug="cafe"),
              client.patch("/api/notebooks/1", headers=user_h, json={"slug": "cafe"})):
        assert r.status_code == 409 and r.get_json() == {"error": "You already have a notebook at that address",
                                                         "code": "slug_taken"}


def test_circled_numbers_dont_break_the_public_page(client, user_h, public):
    for name in ("②", "①", "10²", "2", "１0", "9"):
        _note(client, user_h, title="n", content="x", tags=["Book/" + name])
    client.post("/api/notebooks", headers=user_h, json={"label": "Book"})
    assert public(client, "alice")["notebooks"][0]["chapters"] == ["2", "9", "１0", "10²", "①", "②"]


def test_names_in_every_language(app, client, user_h, admin_h):
    def register(name):
        return client.post("/api/auth/register", json={"username": name, "password": "secret1"})

    def signs_in(name):
        r = client.post("/api/auth/login", json={"username": name, "password": "secret1"})
        return r.status_code == 200 and r.get_json()["user"]["username"]

    for name, typed in (("Émile", "éMILE"), ("Иван", "иван"), ("山田", "山田"), ("Ян", "ЯН"), ("지민", "지민")):
        assert register(name).status_code == 201
        assert signs_in(name) == signs_in(typed) == name
        assert register(typed).status_code == 409
        assert client.get("/api/public/u/" + typed).get_json()["user"]["username"] == name
    n = _note(client, user_h, title="Plan", content="x")
    r = client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "ИВАН"})
    assert r.status_code == 201 and r.get_json()["username"] == "Иван"
    for short in ("ab", "é1", "山", "ａｂ", "山1", ""):
        assert register(short).status_code == 400, short
        assert client.post("/api/admin/users", headers=admin_h, json={"username": short, "password": "secret1"}
                           ).status_code == 400

    # Two accounts that differ only in the case of an accented letter could be made until now: both go on working.
    with app.app_context():
        for name in ("Öz1", "öz1"):
            twin = User(username=name)
            twin.set_password("secret1")
            db.session.add(twin)
        db.session.commit()
        twin = twin.id
    assert signs_in("Öz1") == "Öz1" and signs_in("öz1") == "öz1"
    change = {"username": "öz1", "display_name": "Öz"}
    assert client.patch(f"/api/admin/users/{twin}", headers=admin_h, json=change).status_code == 200
    assert client.patch(f"/api/admin/users/{twin}", headers=admin_h, json={"username": "ALICE"}).status_code == 409


# ---- what else names a label --------------------------------------------------

def moved(client, h, status=200, **body):
    r = client.post("/api/labels/moved", headers=h, json=body)
    assert r.status_code == status, r.get_json()
    return r.get_json()


def named(client, h):
    """The labels notebooks and AI connections name."""
    uses = client.get("/api/labels/uses", headers=h).get_json()
    return {nb["slug"]: nb["label"] for nb in uses["notebooks"]}, [a["labels"] for a in uses["apps"]]


def test_uses_and_moving_with_undo(client, user_h, token):
    for label, more in (("Recipes", {"title": "Küche", "description": "Food"}), ("Recipes/Asian", {}),
                        ("Work", {}), ("recipes", {"slug": "second"})):
        assert client.post("/api/notebooks", headers=user_h, json={"label": label, **more}).status_code == 201
    token(user_h, ["recipes", "Cooking"])
    token(user_h, ["Recipes/Asian"])
    token(user_h)
    before = named(client, user_h)
    assert before == ({"recipes": "Recipes", "recipes-asian": "Recipes/Asian", "work": "Work", "second": "recipes"},
                      [["recipes", "Cooking"], ["Recipes/Asian"]])
    uses = client.get("/api/labels/uses", headers=user_h).get_json()
    assert uses["apps"][0].keys() == {"id", "name", "labels"}
    first = next(nb for nb in uses["notebooks"] if nb["slug"] == "recipes")
    assert first == {"id": 1, "label": "Recipes", "title": "Küche", "slug": "recipes", "url": first["url"]}

    assert moved(client, user_h, **{"from": "Recipes", "to": "Cooking"}) == {"notebooks": 0, "apps": 0, "undo": None}
    done = moved(client, user_h, **{"from": "RECIPES", "to": "Cooking", "notebooks": True, "apps": True})
    assert (done["notebooks"], done["apps"]) == (3, 2)
    assert named(client, user_h) == ({"recipes": "Cooking", "recipes-asian": "Cooking/Asian", "work": "Work",
                                      "second": "Cooking"}, [["Cooking"], ["Cooking/Asian"]])
    for _ in range(2):  # the answer to the first may get lost
        assert moved(client, user_h, undo=done["undo"]) == {"notebooks": 3, "apps": 2, "undo": None}
        assert named(client, user_h) == before


def test_deleting_a_label_and_undo(client, user_h, token):
    _note(client, user_h, title="n", content="x", tags=["Recipes/Asian"])
    for body in ({"label": "Recipes", "title": "Küche", "description": "Food"}, {"label": "Recipes/Asian"}):
        client.post("/api/notebooks", headers=user_h, json=body)
    token(user_h, ["Recipes"])
    client.delete("/api/tags/Recipes?recursive=true", headers=user_h)
    everything = named(client, user_h)
    assert everything[0] == {"recipes": "Recipes", "recipes-asian": "Recipes/Asian"}  # nothing is unpublished by itself
    was = {nb["slug"]: nb for nb in client.get("/api/notebooks", headers=user_h).get_json()["notebooks"]}["recipes"]

    # The labels under a deleted one stay, and so do their notebooks, unless they went as well.
    done = moved(client, user_h, **{"from": "recipes", "to": None, "notebooks": True, "apps": True})
    assert (done["notebooks"], done["apps"]) == (1, 0)  # an app without a label in its limit would see everything
    assert named(client, user_h) == ({"recipes-asian": "Recipes/Asian"}, [["Recipes"]])
    client.post("/api/notebooks", headers=user_h, json={"label": "x", "slug": "recipes"})  # takes the address meanwhile
    for _ in range(2):
        moved(client, user_h, undo=done["undo"])
    back = [nb for nb in client.get("/api/notebooks", headers=user_h).get_json()["notebooks"] if nb["label"] == "Recipes"]
    assert [nb["slug"] for nb in back] == ["recipes-2"]
    assert all(back[0][k] == was[k] for k in ("title", "description", "published_at"))
    assert moved(client, user_h, **{"from": "recipes", "to": None, "notebooks": True, "recursive": True})["notebooks"] == 2


def test_what_is_sent_is_checked(app, client, user_h, token):
    bob_h = _reg(client, "bob")
    client.post("/api/notebooks", headers=user_h, json={"label": "Mine"})
    token(user_h, ["Mine"])
    for body in ({}, {"from": "a"}, {"from": "a", "to": " "}, {"to": "a"}, {"from": 5, "to": "a"}, {"undo": None},
                 {"undo": []}, {"undo": {"notebooks": "x"}}, {"undo": {"apps": [1]}},
                 {"undo": {"notebooks": [{"id": 1, "label": 5}]}}, {"undo": {"notebooks": [{"id": 1, "label": " "}]}},
                 {"undo": {"notebooks": [{"label": "a", "slug": "Bad Slug"}]}},
                 {"undo": {"apps": [{"id": 1, "labels": "x"}]}},
                 {"from": "mine", "to": "y" * 255 + "/z", "notebooks": 1, "undo": {"notebooks": [{"id": 1}]}}):
        moved(client, user_h, 400, **body)
    assert client.post("/api/labels/moved", json={}).status_code == client.get("/api/labels/uses").status_code == 401
    # Somebody else's, or nothing to be limited to: left alone.
    someone = {"notebooks": [{"id": 1, "label": "Hers"}], "apps": [{"id": 1, "labels": ["Hers"]}]}
    assert moved(client, bob_h, undo=someone) == {"notebooks": 0, "apps": 0, "undo": None}
    assert moved(client, user_h, undo={"apps": [{"id": 1, "labels": [" "]}, {"id": {}, "labels": ["a"]}]})["apps"] == 0
    assert named(client, user_h) == ({"mine": "Mine"}, [["Mine"]])
    client.post("/api/notebooks", headers=user_h, json={"label": "Mine/" + "x" * 200})
    r = moved(client, user_h, 400, **{"from": "Mine", "to": "y" * 200, "notebooks": True})
    assert "too long" in r["error"] and named(client, user_h)[0]["mine"] == "Mine"
    with app.app_context():
        assert Notebook.query.count() == 2


def test_renaming_takes_notebooks_and_apps_along(client, user_h, token, public):
    _note(client, user_h, title="Soup", content="x", tags=["Recipes"])
    client.post("/api/notebooks", headers=user_h, json={"label": "Recipes"})
    token(user_h, ["Recipes"])

    def rename(old, new):
        return client.post("/api/tags/rename", headers=user_h, json={"from": old, "to": new}).get_json()

    assert rename("recipes", "Kitchen/Recipes") == {"updated": 1, "merged": 0, "notebooks": 1, "apps": 1}
    assert rename("Kitchen", "kitchen") == {"updated": 1, "merged": 0, "notebooks": 1, "apps": 1}
    assert named(client, user_h) == ({"recipes": "kitchen/Recipes"}, [["kitchen/Recipes"]])
    assert [n["title"] for n in public(client, "alice/recipes")["notes"]] == ["Soup"]
    # Merged with a label that other notes have, they stay behind: those notes would be published, or shown to the app.
    _note(client, user_h, title="Diary", content="private", tags=["Cooking/Notes"])
    assert rename("kitchen/recipes", "Cooking") == {"updated": 1, "merged": 1, "notebooks": 0, "apps": 0}
    assert public(client, "alice/recipes")["notes"] == []
    assert named(client, user_h) == ({"recipes": "kitchen/Recipes"}, [["kitchen/Recipes"]])


@pytest.mark.parametrize("tags, merged", [
    (["Old", "New"], 0),              # shown already
    (["Old/x", "New/x"], 0),
    (["Old", "New/x"], 1),            # a notebook of Old/x didn't show it
    (["New"], 1),
])
def test_what_counts_as_merging(client, user_h, tags, merged):
    _note(client, user_h, title="a", content="x", tags=["Old/x"])
    _note(client, user_h, title="b", content="x", tags=tags)
    client.post("/api/notebooks", headers=user_h, json={"label": "Old/x"})
    r = client.post("/api/tags/rename", headers=user_h, json={"from": "Old", "to": "New"}).get_json()
    assert (r["merged"], r["notebooks"]) == (merged, 1 - merged)


def test_labels_without_a_note_follow_the_person(client, user_h):
    url = "/api/me/label-prefs?extra=1"

    def put(status=200, **prefs):
        r = client.put(url, headers=user_h, json=prefs)
        assert r.status_code == status
        return r.get_json()

    assert put(extra=["Planned", " planned ", "仕事/空", ""], pinned=["Planned"])["extra"] == ["Planned", "仕事/空"]
    # An earlier web app doesn't know about them, and doesn't take them away.
    assert put(pinned=["Work"], colors={"work": "red", "仕事/空": "blue"})["extra"] == ["Planned", "仕事/空"]
    client.post("/api/tags/rename", headers=user_h, json={"from": "仕事", "to": "Job"})
    prefs = client.get(url, headers=user_h).get_json()
    assert prefs == {"pinned": ["Work"], "colors": {"work": "red", "job/空": "blue"}, "sort": "az",
                     "extra": ["Planned", "Job/空"]}
    client.delete("/api/tags/planned", headers=user_h)
    client.delete("/api/tags/job", headers=user_h)
    assert client.get(url, headers=user_h).get_json()["extra"] == ["Job/空"]
    assert put(extra=[])["extra"] == []
    for bad in ("x", [1], None, [str(i) for i in range(501)]):
        put(400, extra=bad)


def test_an_old_web_app_doesnt_take_labels_without_a_note_away(client, user_h):
    """It sends back all it was given, with what was changed there: here before the label was made on another device."""
    url = "/api/me/label-prefs"
    given = client.get(url, headers=user_h).get_json()
    assert client.put(url, headers=user_h, json={"extra": ["Trip/2027"]}).status_code == 200
    assert client.put(url, headers=user_h, json={**given, "pinned": ["Work"]}).status_code == 200
    assert client.get(url + "?extra=1", headers=user_h).get_json() == {"pinned": ["Work"], "colors": {}, "sort": "az",
                                                                       "extra": ["Trip/2027"]}


# ---- what other people can see ------------------------------------------------

def test_public_pages_keep_other_labels_to_themselves(app, client, user_h, public):
    n = _note(client, user_h, title="Pad thai", content="x", tags=["Doctor", "recipes/Asian", "Recipes", "Recipes2"])
    _note(client, user_h, title="Template", content="secret", tags=["Recipes"], is_template=True)
    assert client.post("/api/notebooks", headers=user_h, json={"label": "Recipes"}).get_json()["note_count"] == 1
    page = public(client, "alice/recipes")
    assert [(p["title"], p["tags"]) for p in page["notes"]] == [("Pad thai", ["recipes/Asian", "Recipes"])]
    assert public(client, f"alice/recipes/notes/{n['id']}")["note"]["tags"] == ["recipes/Asian", "Recipes"]
    share = client.post(f"/api/notes/{n['id']}/share", headers=user_h).get_json()["share_id"]
    shared = client.get(f"/api/shared/{share}").get_json()
    assert shared["tags"] == [] and "Doctor" not in json.dumps(shared)


def test_public_places(app, client, user_h):
    from app.social import public_places
    for label in ("Blog", "Blog/Reise", "Work"):
        client.post("/api/notebooks", headers=user_h, json={"label": label})
    with app.app_context():
        assert [p["label"] for p in public_places(user(), ["x", "blog/REISE/Rom"])] == ["Blog", "Blog/Reise"]
        assert public_places(user(), ["Blo"]) == []
        assert public_places(user(), ["Work"])[0]["url"].endswith("/u/alice/work")
    assert client.put("/api/modules/notebooks", headers=user_h, json={"enabled": False}).status_code == 200
    with app.app_context():
        assert public_places(user(), ["Blog"]) == []


def test_notes_locked_the_old_way_stay_out_of_graph_and_title_search(app, client, user_h):
    _note(client, user_h, title="PIN only", content="[[Open]]", locked=True)
    _note(client, user_h, title="Open", content="[[PIN only]]")
    g = client.get("/api/graph", headers=user_h).get_json()
    assert [n["title"] for n in g["nodes"]] == ["Open"] and g["edges"] == []
    with app.app_context():
        assert svc.search(user(), title="PIN")[1] == 0


@pytest.fixture
def shared_note(client, user_h):
    """Alice's note, shared with bob, organised differently by both. (note id, alice's headers, bob's headers)"""
    bob_h = _reg(client, "bob")
    n = _note(client, user_h, title="Trip", content="- [ ] pack [[Other]]", tags=["Finance", "Hers"], pinned=True,
              color="red")
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    client.patch(f"/api/notes/{n['id']}/mine", headers=bob_h, json={"tags": ["Projects/Été", "Mine"], "color": "blue"})
    _note(client, bob_h, title="Other", content="bob's own, and newer")
    return n["id"], user_h, bob_h


def test_your_own_labels_and_pin_count_on_a_note_shared_with_you(app, client, shared_note):
    nid, alice_h, bob_h = shared_note
    for indexed in (False, True):
        if indexed:
            with app.app_context():
                ensure_search_index()
        assert titles(client, bob_h, q="ÉTÉ") == titles(client, bob_h, q="mine") == ["Trip"]
        assert titles(client, bob_h, q="hers") == titles(client, bob_h, q="finance") == []
        assert titles(client, alice_h, q="hers") == ["Trip"] and titles(client, alice_h, q="mine") == []
        assert titles(client, bob_h, q="pack mine") == ["Trip"]
    # Pinned by its owner, not by bob: his newer note comes first, until he pins it himself.
    def first():
        with app.app_context():
            return (client.get("/api/notes", headers=bob_h).get_json()["notes"][0]["title"],
                    svc.search(user("bob"))[0][0].title)
    assert first() == ("Other", "Other")
    client.patch(f"/api/notes/{nid}/mine", headers=bob_h, json={"pinned": True})
    assert first() == ("Trip", "Trip")
    with app.app_context():
        bob = user("bob")
        assert svc.labels(bob) == [("Mine", 1), ("Projects/Été", 1)]
        assert svc.labels(bob, ["projects"]) == [("Mine", 1), ("Projects/Été", 1)]
        assert svc.labels(bob, ["Finance"]) == []

    def graph(**q):
        nodes = client.get("/api/graph", query_string=q, headers=bob_h).get_json()["nodes"]
        return {n["title"]: (n["tags"], n["color"]) for n in nodes}
    assert graph()["Trip"] == (["Projects/Été", "Mine"], "blue")
    assert set(graph(label="projects/ÉTÉ")) == {"Trip"} and graph(label="Finance") == {}
    client.patch(f"/api/notes/{nid}/mine", headers=bob_h, json={"archived": True})
    assert set(graph()) == {"Other"} and set(graph(include_archived="true")) == {"Trip", "Other"}


def test_an_ai_app_limited_to_labels_goes_by_yours(client, shared_note, token, mcp_client):  # noqa: F811
    nid, _, bob_h = shared_note
    yours, hers = token(bob_h, ["projects/été"]), token(bob_h, ["Finance"])
    for name, args in (("list_notes", {}), ("search_notes", {"query": "pack"}), ("find_note", {"title": "trip"}),
                       ("get_note", {"note_id": nid}), ("list_tasks", {}), ("graph_overview", {}),
                       ("search_notes", {"query": "", "label": "Projects"})):
        text, failed = tool(mcp_client, yours, name, **args)
        assert ("Trip" in text or "1 note(s)" in text) and not failed, (name, text)
        text, failed = tool(mcp_client, hers, name, **args)
        assert "Trip" not in text and "pack" not in text and nid not in text, (name, text)
    everything = token(bob_h)
    assert "pack" in tool(mcp_client, everything, "list_tasks", label="Projects")[0]
    assert "pack" not in tool(mcp_client, everything, "list_tasks", label="Finance")[0]


def test_a_note_from_a_shared_template_gets_your_labels(client, shared_note, token, mcp_client):  # noqa: F811
    nid, alice_h, bob_h = shared_note
    client.patch(f"/api/notes/{nid}", headers=alice_h, json={"is_template": True})
    text, failed = tool(mcp_client, token(bob_h), "create_note", title="From it", template_id=nid)
    assert not failed, text
    made = next(n for n in client.get("/api/notes", headers=bob_h).get_json()["notes"] if n["title"] == "From it")
    assert made["tags"] == ["Projects/Été", "Mine"]


def test_an_ai_app_renames_its_own_limit(app, client, user_h, token, mcp_client):  # noqa: F811
    _note(client, user_h, title="Plan", content="x", tags=["Jobs/A"])
    t = token(user_h, ["Jobs/A"])
    assert client.post("/api/tags/rename", headers=user_h, json={"from": "Jobs", "to": "Career"}).status_code == 200
    assert "Plan" in tool(mcp_client, t, "list_notes")[0]
    with app.app_context():
        assert McpGrant.query.one().label_limit == ["Career/A"]


def test_marketplace_search_reads_labels(client, user_h):
    for title, tag in (("Rezept", "Übung"), ("Percent", "50%")):
        assert client.post("/api/marketplace", headers=user_h, json={
            "title": title, "content": "text", "tags": [tag]}).status_code == 201
    for q, found in (("übung", ["Rezept"]), ("üb", ["Rezept"]), ("50%", ["Percent"]), ("5_%", []), ("u00dc", [])):
        r = client.get("/api/marketplace", query_string={"q": q}, headers=user_h).get_json()
        assert [t["title"] for t in r["templates"]] == found, q
