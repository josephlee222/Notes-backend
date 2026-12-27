"""What AI apps may see, change and publish, and what is remembered of it: everyone's own settings of a shared note, old
versions, public labels, label limits, locked notes and the activity log."""
import ast
import json
import logging
import re
import uuid
from pathlib import Path

import pytest

import mcp_server
from app.extensions import db
from app.models import McpAudit, McpGrant, Note, Notebook, NoteVersion, utcnow

from .conftest import login
from .test_mcp import _make_user, call, mcp_client, new_note, pat, rpc  # noqa: F401
from .test_mcp_cards import cards, initialize, raw_call, wait_capable  # noqa: F401
from .test_mcp_tools import BAD, NO_NOTE

NO_SHARE = ("notes:read", "notes:write", "notes:trash")
ALL = (*NO_SHARE, "notes:share")
SITE = "https://notes.cat2.link/u/alice"


class App:
    """A connected AI app: app(tool, ...) -> its text, app.wrong(tool, ...) -> the text of the error, app.confirm(...) ->
    (the preview, the answer)."""

    def __init__(self, server, token):
        self.server, self.token = server, token

    def _call(self, name, args, error):
        text, err = call(self.server, self.token, name, **args)
        assert err is error, text
        return text

    def __call__(self, name, **args):
        return self._call(name, args, False)

    def wrong(self, name, **args):
        return self._call(name, args, True)

    def confirm(self, name, **args):
        preview = self(name, **args)
        assert "Nothing has changed yet" in preview, preview
        return preview, self(name, **args, confirm_token=token_in(preview))


def token_in(preview):
    return re.search(r'confirm_token="([^"]+)"', preview).group(1)


@pytest.fixture
def connect(client, mcp_client):  # noqa: F811
    def connect(h, scopes=ALL, labels=None):
        r = client.post("/api/mcp/tokens", headers=h, json={"name": "test", "scopes": list(scopes), "days": 30,
                                                            "label_limit": labels})
        assert r.status_code == 201, r.get_json()
        return App(mcp_client, r.get_json()["token"])
    return connect


@pytest.fixture
def bob_h(client):
    return login(client, *_make_user(client, "bob"))


def get(client, h, n):
    return client.get(f"/api/notes/{n['id']}", headers=h).get_json()


def share(client, h, n, username, permission="view"):
    r = client.post(f"/api/notes/{n['id']}/collaborators", headers=h, json={"username": username, "permission": permission})
    assert r.status_code == 201, r.get_json()


def publish(client, h, label, **more):
    r = client.post("/api/notebooks", headers=h, json={"label": label, **more})
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def public_titles(client, slug):
    return sorted(n["title"] for n in client.get(f"/api/public/u/alice/{slug}").get_json()["notes"])


# ---- everyone's own settings of a shared note ------------------------------------

@pytest.mark.parametrize("permission", ["view", "edit"])
def test_own_labels_pin_and_reminder_of_a_shared_note(client, user_h, bob_h, connect, permission):
    n = new_note(client, user_h, title="Trip", content="- [ ] book", tags=["Owner", "Secretlabel"], color="red")
    share(client, user_h, n, "bob", permission)
    client.patch(f"/api/notes/{n['id']}/mine", headers=bob_h, json={"tags": ["MyWork", "Trip"]})
    n, bob = get(client, user_h, n), connect(bob_h)
    assert "Updated 1 note(s)" in bob("set_note_properties", note_ids=[n["id"]], add_labels=["Urgent"], pinned=True)
    assert get(client, bob_h, n)["tags"] == ["MyWork", "Trip", "Urgent"]
    bob("set_note_properties", note_ids=[n["id"]], remove_labels=["trip"], archived=True, color="blue")
    assert "Reminder set for 2031-01-02T09:00:00+08:00" in bob("set_reminder", note_id=n["id"],
                                                               reminder_at="2031-01-02T09:00:00+08:00")
    theirs = get(client, bob_h, n)
    assert (theirs["tags"], theirs["pinned"], theirs["archived"], theirs["color"], theirs["reminder_at"]) == (
        ["MyWork", "Urgent"], True, True, "blue", "2031-01-02T01:00:00Z")
    assert get(client, user_h, n) == n  # nothing the owner sees is different
    # Many at once: by bob's labels, never by the owner's.
    assert bob("update_notes_matching", label="Secretlabel", set_pinned=False, archived="include") == "No notes match."
    preview, done = bob.confirm("update_notes_matching", label="MyWork", archived="only", add_labels=["Done"], set_archived=False)
    assert "This will add labels Done, unarchive on 1 note(s): Trip." in preview and "Changed 1 note(s)" in done
    theirs = get(client, bob_h, n)
    assert theirs["tags"] == ["MyWork", "Urgent", "Done"] and theirs["archived"] is False
    assert get(client, user_h, n) == n
    # The text and the template flag aren't theirs.
    if permission == "view":
        assert "view access" in bob.wrong("append_to_note", note_id=n["id"], text="x")
    assert "only its owner" in bob.wrong("set_note_properties", note_ids=[n["id"]], is_template=True)


def test_card_moves_a_reminder_of_a_view_only_note(app, client, user_h, admin_h, cards):  # noqa: F811
    n = new_note(client, user_h, title="Trip", content="x")
    share(client, user_h, n, "admin")
    n, token = get(client, user_h, n), pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    res = raw_call(cards, token, "ui_set_reminder", note_id=n["id"], reminder_at="2031-01-02T09:00:00Z")
    assert not res.get("isError"), res
    assert get(client, admin_h, n)["reminder_at"] == "2031-01-02T09:00:00Z"
    assert get(client, user_h, n) == n


def test_a_label_limit_goes_by_the_own_labels(client, user_h, bob_h, connect):
    n = new_note(client, user_h, title="Trip", content="- [ ] book the train", tags=["Finance"])
    share(client, user_h, n, "bob")
    client.patch(f"/api/notes/{n['id']}/mine", headers=bob_h, json={"tags": ["Projects/2027"]})
    mine, owners = connect(bob_h, labels=["Projects"]), connect(bob_h, labels=["Finance"])
    assert "Trip" in mine("list_notes") and "book the train" in mine("list_tasks")
    assert owners("list_notes") == "No notes yet." and "not found" in owners.wrong("get_note", note_id=n["id"])
    # What would take the note out of sight is refused, and says why.
    text = mine.wrong("set_note_properties", note_ids=[n["id"]], remove_labels=["projects/2027"])
    assert "can only use notes under: Projects. Keep one of those labels" in text
    assert "can only use notes under" in mine.wrong("update_notes_matching", query="train", remove_labels=["Projects/2027"])
    assert get(client, bob_h, n)["tags"] == ["Projects/2027"]
    mine("set_note_properties", note_ids=[n["id"]], add_labels=["Projects"], remove_labels=["projects/2027"])
    assert get(client, bob_h, n)["tags"] == ["Projects"]


def test_a_note_in_the_trash_gets_no_reminder(client, user_h, connect):
    n = new_note(client, user_h, title="Trip", content="x")
    client.delete(f"/api/notes/{n['id']}", headers=user_h)
    app = connect(user_h)
    assert "in the trash" in app.wrong("set_reminder", note_id=n["id"], reminder_at="2031-01-02T09:00:00Z")


@pytest.mark.parametrize("stored", ['["Work', '"Work"', "{}", "[]", "null", "[1]", '["Work", ""]', " "])
def test_an_unreadable_label_limit_shows_nothing(app, client, user_h, connect, stored):
    n = new_note(client, user_h, title="Private", content="x", tags=["Work"])
    ai = connect(user_h, labels=["Work"])
    assert "Private" in ai("list_notes")
    with app.app_context():
        db.session.execute(db.text("UPDATE mcp_grants SET label_limit_json = :v"), {"v": stored})
        db.session.commit()
    for tool, args in (("list_notes", {}), ("get_note", {"note_id": n["id"]}), ("create_note", {"title": "x"}),
                       ("list_labels", {}), ("rename_label", {"old": "Work", "new": "Home"})):
        text = ai.wrong(tool, **args)
        assert "sees nothing" in text and "choose them again" in text
    # The web app gets a list without any, which is not the "null" of all notes.
    assert client.get("/api/mcp/tokens", headers=user_h).get_json()["tokens"][0]["label_limit"] == []
    grant = client.get("/api/labels/uses", headers=user_h).get_json()
    assert grant["apps"] == []


# ---- old versions ----------------------------------------------------------------

def test_old_versions_take_edit_rights_from_the_day_of_sharing(app, client, user_h, bob_h, connect):
    n = new_note(client, user_h, title="Offer", content="salary expectation 90k")
    owner, bob = connect(user_h), connect(bob_h)
    owner("update_note", note_id=n["id"], content="public text", expected_updated_at=n["updated_at"])
    old = re.search(r"version (\d+)", owner("list_versions", note_id=n["id"])).group(1)
    share(client, user_h, n, "bob", "view")
    calls = (("list_versions", {}), ("get_version", {"version_id": int(old)}), ("restore_version", {"version_id": int(old)}))
    for tool, args in calls:
        assert "view access" in bob.wrong(tool, note_id=n["id"], **args)
    share_again = client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h,
                              json={"username": "bob", "permission": "edit"})
    assert share_again.status_code == 200
    assert bob("list_versions", note_id=n["id"]) == "No saved versions since the note was shared with the user."
    for tool, args in calls[1:]:
        assert "Version not found" in bob.wrong(tool, note_id=n["id"], **args)
    bob("append_to_note", note_id=n["id"], text="more")
    listed = bob("list_versions", note_id=n["id"])
    assert listed.count("- version") == 1 and f"version {old} " not in listed
    new = int(re.search(r"version (\d+)", listed).group(1))
    assert "public text" in bob("get_version", note_id=n["id"], version_id=new)
    assert "Restored" in bob.confirm("restore_version", note_id=n["id"], version_id=new)[1]
    assert "90k" in owner("get_version", note_id=n["id"], version_id=int(old))


def test_versions_from_when_a_note_was_locked(app, client, user_h, connect):
    n = new_note(client, user_h, title="Was locked", content="x")
    with app.app_context():
        v = NoteVersion(note_id=n["id"], title="", content="", encrypted="{}", created_at=utcnow())
        db.session.add(v)
        db.session.commit()
        locked = v.id
    ai = connect(user_h)
    assert ai("list_versions", note_id=n["id"]) == "No saved versions."
    assert "Version not found" in ai.wrong("get_version", note_id=n["id"], version_id=locked)
    assert "Version not found" in ai.wrong("restore_version", note_id=n["id"], version_id=locked)


# ---- public labels ---------------------------------------------------------------

@pytest.fixture
def recipes(client, user_h):
    """The label Recipes is a public notebook with one note, Soup."""
    publish(client, user_h, "Recipes")
    return new_note(client, user_h, title="Soup", content="water", tags=["recipes"])


def test_without_sharing_nothing_becomes_public(app, client, user_h, bob_h, connect, recipes):
    ai = connect(user_h, NO_SHARE)
    plain = new_note(client, user_h, title="Diary", content="secret", tags=["Drafts"])
    template = new_note(client, user_h, title="Menu", content="x", tags=["Recipes/Menu"], is_template=True)
    archived = new_note(client, user_h, title="Old pie", content="x", tags=["Recipes"], archived=True)
    binned = new_note(client, user_h, title="Binned", content="x", tags=["Recipes"])
    client.delete(f"/api/notes/{binned['id']}", headers=user_h)
    linked = new_note(client, user_h, title="Linked", content="x")
    client.post(f"/api/notes/{linked['id']}/share", headers=user_h)
    client.delete(f"/api/notes/{linked['id']}", headers=user_h)
    other = new_note(client, bob_h, title="Cake", content="x", tags=["RECIPES"])
    listing = client.post("/api/marketplace", headers=bob_h, json={"note_id": other["id"], "tags": ["Recipes/Cakes"]}).get_json()["id"]
    for tool, args in (
        ("create_note", {"title": "Pie", "labels": ["recipes/Sweet"]}),
        ("create_note", {"title": "Pie", "template_id": template["id"]}),
        ("set_note_properties", {"note_ids": [plain["id"]], "add_labels": ["Recipes"]}),
        ("set_note_properties", {"note_ids": [archived["id"]], "archived": False}),
        ("set_note_properties", {"note_ids": [template["id"]], "is_template": False}),
        ("update_notes_matching", {"query": "secret", "add_labels": ["Recipes"]}),
        ("update_notes_matching", {"label": "Recipes", "archived": "only", "set_archived": False}),
        ("rename_label", {"old": "Drafts", "new": "Recipes"}),
        ("rename_label", {"old": "Drafts", "new": "Recipes/Drafts"}),
        ("install_template", {"template_id": listing}),
        ("restore_from_trash", {"note_id": binned["id"]}),
        ("restore_from_trash", {"note_id": linked["id"]}),
    ):
        text = ai.wrong(tool, **args)
        assert "where anyone can read it, at https://notes.cat2.link/" in text and "isn't allowed to share notes" in text, tool
    assert public_titles(client, "recipes") == ["Soup"]
    with app.app_context():
        assert Note.query.count() == 7 and Note.query.filter(Note.deleted_at.isnot(None)).count() == 2
        assert {r.summary for r in McpAudit.query.filter_by(outcome="error")} == {"missing notes:share"}
    # A label on a note that is hidden for now would make it public later, so that is refused too. Everything else works.
    hidden = new_note(client, user_h, title="Hidden", content="x", archived=True)
    assert "anyone can read" in ai.wrong("set_note_properties", note_ids=[hidden["id"]], add_labels=["Recipes"])
    ai("set_note_properties", note_ids=[archived["id"], recipes["id"]], pinned=True, add_labels=["Recipes/Favourites", "Tried"])
    ai("set_note_properties", note_ids=[recipes["id"]], archived=True)
    ai.confirm("rename_label", old="Tried", new="Done")
    assert "Created" in ai("create_note", title="Pie", labels=["Drafts"])


def test_a_connection_is_told_what_it_cannot_undo(client, user_h, connect, recipes):
    """What takes a note off a public page is allowed without notes:share, but its way back isn't."""
    ai, only_user = connect(user_h, NO_SHARE), "Only the user can undo that for {}, in Notes"
    private = new_note(client, user_h, title="Diary", content="x")["id"]
    linked = new_note(client, user_h, title="Linked", content="x")["id"]
    client.post(f"/api/notes/{linked}/share", headers=user_h)
    for flag in ("archived", "is_template"):
        text = ai("set_note_properties", note_ids=[recipes["id"], private, linked], **{flag: True})
        assert text.endswith(only_user.format("Soup") + ": this connection isn't allowed to make notes public.")
        assert "anyone can read" in ai.wrong("set_note_properties", note_ids=[recipes["id"]], **{flag: False})
        assert "Only" not in ai("set_note_properties", note_ids=[private, linked], **{flag: False})  # (the link was there all along)
        client.patch(f"/api/notes/{recipes['id']}", headers=user_h, json={flag: False})
    assert only_user.format("Soup") in ai("set_note_properties", note_ids=[recipes["id"]], remove_labels=["recipes"])
    client.patch(f"/api/notes/{recipes['id']}", headers=user_h, json={"tags": ["Recipes"]})
    for text in ai.confirm("update_notes_matching", label="Recipes", set_archived=True):
        assert only_user.format("Soup") in text
    client.patch(f"/api/notes/{recipes['id']}", headers=user_h, json={"archived": False})
    preview, done = ai.confirm("trash_note", note_ids=[recipes["id"], private, linked])
    assert only_user.format("Soup, Linked") in preview and only_user.format("Soup, Linked") in done
    assert "Use restore_from_trash to undo." in done and "Restored" in ai("restore_from_trash", note_id=private)
    for n in (recipes["id"], linked):
        assert "anyone can read" in ai.wrong("restore_from_trash", note_id=n)
        client.put(f"/api/notes/{n}", headers=user_h, json={"deleted": False})
    assert "restore_from_trash" not in ai.confirm("trash_note", note_ids=[linked])[1]
    # One that may share brings them back, and is told where they are then.
    ai = connect(user_h)
    assert "Only the user" not in ai("set_note_properties", note_ids=[recipes["id"]], archived=True)
    assert "Only the user" not in "".join(ai.confirm("trash_note", note_ids=[recipes["id"]]))


@pytest.mark.parametrize("scopes", [ALL, NO_SHARE])
def test_a_label_nobody_asked_for_does_not_publish(app, client, user_h, admin_h, connect, cards, recipes, scopes):  # noqa: F811
    ai = connect(user_h, scopes, labels=["Recipes/New", "Personal", "Work"])
    for labels in (None, ["Health"]):
        text = ai("create_note", title="Doctor on Monday", labels=labels)
        assert 'It got the label "Personal", because this connection only sees some labels.' in text and "public" not in text
    assert "It got" not in ai("create_note", title="Meeting", labels=["work/Now"])
    assert public_titles(client, "recipes") == ["Soup"]
    # With nothing but public labels it has to say so itself.
    ai = connect(user_h, scopes, labels=["Recipes"])
    assert "anyone c" in ai.wrong("create_note", title="Pie")
    if scopes == ALL:
        assert "give it one of them: Recipes." in ai.wrong("create_note", title="Pie")
        assert "now public at" in ai("create_note", title="Cake", labels=["Recipes"])
    assert public_titles(client, "recipes") == ["Cake", "Soup"][scopes == NO_SHARE:]
    # Quick add in a card, for someone without a "Tasks" note.
    publish(client, admin_h, "Blog")
    ai = connect(admin_h, scopes, labels=["Blog"])
    initialize(cards, ai.token)
    wait_capable(app)
    res = raw_call(cards, ai.token, "ui_add_task", text="buy medicine")
    assert res["isError"] and "anyone c" in res["content"][0]["text"]
    ai = connect(admin_h, scopes, labels=["Blog", "Personal"])
    initialize(cards, ai.token)
    wait_capable(app)
    assert not raw_call(cards, ai.token, "ui_add_task", text="buy medicine").get("isError")
    with app.app_context():
        assert [n.tags for n in Note.query.filter_by(title="Tasks")] == [["Personal"]]


def test_publishing_is_for_what_the_preview_said(client, user_h, connect):
    ai = connect(user_h)
    pie = new_note(client, user_h, title="Pie", content="flour", tags=["Recipes"])
    preview = ai("publish_notebook", label="Recipes")
    new_note(client, user_h, title="Diary", content="x", tags=["Recipes"])
    again = ai("publish_notebook", label="Recipes", confirm_token=token_in(preview))
    assert "no longer what the last preview said" in again and "2 note(s) now: " in again and "Diary" in again
    assert client.get("/api/public/u/alice/recipes").status_code == 404
    assert "Published" in ai("publish_notebook", label="Recipes", confirm_token=token_in(again))

    preview = ai("publish_template", note_id=pie["id"])
    client.patch(f"/api/notes/{pie['id']}", headers=user_h, json={"content": "secret"})
    again = ai("publish_template", note_id=pie["id"], confirm_token=token_in(preview))
    assert "no longer what the last preview said" in again and "(6 chars)" in again
    client.patch(f"/api/notes/{pie['id']}", headers=user_h, json={"pinned": True})  # which nobody else will see
    assert "Published" in ai("publish_template", note_id=pie["id"], confirm_token=token_in(again))


def test_what_becomes_public_is_said_and_confirmed(app, client, user_h, connect, recipes):
    ai = connect(user_h)
    pie = new_note(client, user_h, title="Pie", content="x", tags=["Drafts"])
    tea = new_note(client, user_h, title="Tea", content="x")
    # A new note: said, not asked.
    text = ai("create_note", title="Cake", labels=["recipes/Sweet"])
    made = re.search(r"id `([^`]+)`", text).group(1)
    assert text.endswith(f" This note is now public at {SITE}/recipes/{made}.")
    assert client.get(f"/api/public/u/alice/recipes/notes/{made}").status_code == 200
    # A private one: asked first.
    preview, done = ai.confirm("set_note_properties", note_ids=[pie["id"]], add_labels=["Recipes"], pinned=True)
    assert "This will add labels Recipes, pin on 1 note(s): Pie. Anyone will then be able to read Pie at " \
           f"{SITE}/recipes." in preview
    assert done.endswith(f" This note is now public at {SITE}/recipes/{pie['id']}.")
    # One that is public already is changed straight away, also into a second notebook.
    publish(client, user_h, "Best")
    text = ai("set_note_properties", note_ids=[pie["id"]], add_labels=["Best"], color="red")
    assert text.endswith(f"This note is now public at {SITE}/best/{pie['id']}.")
    assert "public" not in ai("set_note_properties", note_ids=[pie["id"]], pinned=False)
    # Hidden notes aren't public, and are once they come out.
    ai("set_note_properties", note_ids=[tea["id"]], archived=True)
    assert "public" not in ai("set_note_properties", note_ids=[tea["id"]], add_labels=["Recipes"])
    preview, done = ai.confirm("set_note_properties", note_ids=[tea["id"], pie["id"]], archived=False)
    assert f"Anyone will then be able to read Tea at {SITE}/recipes." in preview
    assert done.endswith(f"Now public at {SITE}/recipes: Tea.")
    # Out of the trash.
    client.delete(f"/api/notes/{tea['id']}", headers=user_h)
    assert ai("restore_from_trash", note_id=tea["id"]).endswith(f"This note is now public at {SITE}/recipes/{tea['id']}.")
    assert public_titles(client, "recipes") == ["Cake", "Pie", "Soup", "Tea"]
    # With the feature off there are no public pages.
    assert client.put("/api/modules/notebooks", headers=user_h, json={"enabled": False}).status_code == 200
    assert client.get("/api/public/u/alice/recipes").status_code == 404
    assert "public" not in ai("create_note", title="Bread", labels=["Recipes"])


def test_a_confirmation_ends_when_the_label_is_published(client, user_h, connect):
    ai = connect(user_h)
    new_note(client, user_h, title="Pie", content="x", tags=["Drafts"])
    preview = ai("update_notes_matching", label="Drafts", add_labels=["Recipes"])
    assert "Anyone" not in preview
    publish(client, user_h, "Recipes")
    text = ai("update_notes_matching", label="Drafts", add_labels=["Recipes"], confirm_token=token_in(preview))
    assert "no longer what the last preview said" in text and f"be able to read Pie at {SITE}/recipes" in text
    assert public_titles(client, "recipes") == []
    text = ai("update_notes_matching", label="Drafts", add_labels=["Recipes"], confirm_token=token_in(text))
    assert text == f"Changed 1 note(s): add labels Recipes. Now public at {SITE}/recipes: Pie."


def test_edits_say_that_a_note_is_public(client, user_h, bob_h, connect, recipes):
    linked = new_note(client, user_h, title="Linked", content="one two")
    client.post(f"/api/notes/{linked['id']}/share", headers=user_h)
    private = new_note(client, user_h, title="Private", content="one two", tags=["Recipes"], archived=True)
    share(client, user_h, recipes, "bob", "edit")
    for ai, n in ((connect(user_h, NO_SHARE), recipes), (connect(bob_h), recipes), (connect(user_h), linked), (connect(user_h), private)):
        mark = f"\"{n['title']}\"" + " (this note is public)" * (n is not private)
        assert f"Added to {mark} (updated_at" in ai("append_to_note", note_id=n["id"], text="- [ ] tea\n\nthree")
        assert f"Replaced in {mark} (updated_at" in ai("replace_in_note", note_id=n["id"], find="three", replace="3")
        assert ai("update_task", note_id=n["id"], text="tea", done=True).startswith(f"Line 2 of {mark} now reads")
        now = re.search(r"updated_at: (\S+)", ai("get_note", note_id=n["id"])).group(1)
        assert f"Saved {mark} (updated_at" in ai("update_note", note_id=n["id"], content="new", expected_updated_at=now)
        version = int(re.search(r"version (\d+)", ai("list_versions", note_id=n["id"])).group(1))
        preview, done = ai.confirm("restore_version", note_id=n["id"], version_id=version)
        assert f"the current text of {mark}" in preview and f"Restored {mark}" in done
        client.put(f"/api/notes/{n['id']}", headers=user_h, json={"content": "one two"})


def test_a_template_with_a_public_label(client, user_h, bob_h, connect, recipes):
    other = new_note(client, bob_h, title="Cake", content="x", tags=["Recipes/Cakes"])
    listing = client.post("/api/marketplace", headers=bob_h, json={"note_id": other["id"], "tags": ["Recipes/Cakes"]}).get_json()["id"]
    text = connect(user_h)("install_template", template_id=listing)
    assert f"Notes made from it are public at {SITE}/recipes: they get its label \"Recipes\"." in text
    assert public_titles(client, "recipes") == ["Soup"]


def test_hidden_is_what_public_pages_leave_out(app, client, user_h, recipes):
    """hidden() is the Python side of _in_notebook."""
    from app.social import _notebook_notes, hidden
    for change in ({"archived": True}, {"is_template": True}, {"deleted": True}, {"locked": True}, {"pinned": True}, {}):
        new_note(client, user_h, title=json.dumps(change), content="x", tags=["Recipes"], **change)
    with app.app_context():
        shown = {n.id for n in _notebook_notes(Notebook.query.one())}
        assert len(shown) == 3 and shown == {n.id for n in Note.query if not hidden(n)}


# ---- renaming a label ------------------------------------------------------------

def test_rename_preview_says_what_goes_along(app, client, user_h, connect):
    publish(client, user_h, "Recipes/Cakes", title="Baking")
    connect(user_h, labels=["Recipes"])
    for title, tags in (("A", ["Recipes"]), ("B", ["recipes/Cakes", "Recipes"]), ("C", ["Recipes/Soup"]), ("D", ["Other"])):
        new_note(client, user_h, title=title, content="x", tags=tags)
    client.delete(f"/api/notes/{new_note(client, user_h, title='E', content='x', tags=['Recipes'])['id']}", headers=user_h)
    ai = connect(user_h, NO_SHARE)
    assert "No label called" in ai.wrong("rename_label", old="Recipe", new="Food")
    assert "its name already" in ai.wrong("rename_label", old="other", new="Other")
    preview, done = ai.confirm("rename_label", old="recipes", new="Food")
    assert "on 4 note(s), 1 of them in the trash, including labels nested under it" in preview
    assert "Public notebooks that name it go along: Baking." in preview
    assert "AI connections limited to it go along: test." in preview
    assert "exists" not in preview and "Anyone" not in preview  # they were public before
    assert 'Renamed "recipes" to "Food" on 4 note(s).' in done and "went along: Baking." in done
    assert public_titles(client, "recipes-cakes") == ["B"]
    with app.app_context():
        assert Notebook.query.one().label == "Food/Cakes"
        assert sorted(str(g.label_limit) for g in McpGrant.query) == ["None", "['Food']"]
        row = McpAudit.query.filter_by(tool="rename_label", outcome="ok").one()
        assert row.count == 4 and len(json.loads(row.note_ids)) == 4 and row.summary == "renamed a label on 4 note(s)"


def test_rename_preview_says_what_a_merge_does(app, client, user_h, bob_h, connect):
    publish(client, user_h, "Recipes", title="My recipes")
    publish(client, user_h, "Work", title="My work")
    connect(user_h, labels=["Recipes"])
    for title, tags in (("A", ["Recipes"]), ("B", ["Recipes/Cakes"]), ("C", ["Work"]), ("D", ["Work/Old"]), ("Both", ["recipes", "WORK"])):
        new_note(client, user_h, title=title, content="x", tags=tags)
    theirs = new_note(client, bob_h, title="Theirs", content="x", tags=["Bobs"])
    share(client, bob_h, theirs, "alice")
    client.patch(f"/api/notes/{theirs['id']}/mine", headers=user_h, json={"tags": ["Work"]})
    ai = connect(user_h)
    preview = ai("rename_label", old="Recipes", new="Work")
    assert 'to "Work" on 3 note(s), including' in preview
    assert '"Work" already exists on 4 note(s): the two labels will be merged, and that can\'t be undone.' in preview
    assert "3 note(s) won't be in the public notebook My recipes any more, which leaves it empty." in preview
    assert "These AI connections will see fewer notes: test (3 fewer)." in preview and "more notes" not in preview
    assert re.search(f"Anyone will then be able to read (A, B|B, A) at {SITE}/work\\.", preview) and "go along" not in preview
    # Someone else's label moves in before the user agrees: that is another merge.
    new_note(client, user_h, title="E", content="x", tags=["Work"])
    again = ai("rename_label", old="Recipes", new="Work", confirm_token=token_in(preview))
    assert "no longer what the last preview said" in again and "already exists on 5 note(s)" in again
    done = ai("rename_label", old="Recipes", new="Work", confirm_token=token_in(again))
    assert re.search(f"on 3 note\\(s\\)\\. Now public at {SITE}/work: (A, B|B, A)\\.$", done)
    assert public_titles(client, "recipes") == [] and "A" in public_titles(client, "work")


def test_a_merge_is_said_when_the_notes_have_both_labels(client, user_h, connect):
    """Then nothing else gets into the notebook, so it goes along, but which notes had the new label is lost all the same."""
    publish(client, user_h, "Recipes", title="My recipes")
    new_note(client, user_h, title="A", content="x", tags=["Recipes", "Favourites"])
    new_note(client, user_h, title="B", content="x", tags=["Recipes"])
    preview = connect(user_h, NO_SHARE)("rename_label", old="Recipes", new="Favourites")
    assert '"Favourites" already exists on 1 note(s): the two labels will be merged' in preview
    assert "go along: My recipes." in preview and "Anyone" not in preview


def test_a_notebook_of_the_parent_label_can_be_left_empty(client, user_h, connect):
    publish(client, user_h, "Food", title="All food")
    new_note(client, user_h, title="Pie", content="x", tags=["Food/Cakes"])
    ai = connect(user_h, NO_SHARE)
    gone = "1 note(s) won't be in the public notebook All food any more"
    assert f"{gone}, which leaves it empty." in ai("rename_label", old="Food/Cakes", new="Cakes")
    new_note(client, user_h, title="Soup", content="x", tags=["Food"])
    assert f"{gone}." in ai("rename_label", old="Food/Cakes", new="Cakes")


def test_rename_preview_says_who_sees_other_notes_then(client, user_h, bob_h, connect):
    limited, ai = connect(user_h, labels=["Work"]), connect(user_h)
    for title, tags in (("Plan", ["Work"]), ("Therapy", ["Health"]), ("Salary", ["Money"]), ("Clients", ["Work/Clients"]), ("Old", ["Work/Old"])):
        new_note(client, user_h, title=title, content="x", tags=tags)
    theirs = new_note(client, bob_h, title="Theirs", content="x")  # by the user's own labels, as everywhere
    share(client, bob_h, theirs, "alice")
    client.patch(f"/api/notes/{theirs['id']}/mine", headers=user_h, json={"tags": ["Health"]})
    for old, new, said, seen in (("Health", "Work", "more notes: test (2 more).", 5), ("Money", "work/Money", "more notes: test (1 more).", 6),
                                 ("Work/Clients", "Clients", "fewer notes: test (1 fewer).", 5), ("Work/Old", "Work/New", "", 5)):
        preview, _ = ai.confirm("rename_label", old=old, new=new)
        assert said in preview and preview.count("AI connections") == bool(said), preview
        assert limited("list_notes").startswith(f"{seen} note(s)")


def test_a_limited_connection_renames_only_what_it_sees(app, client, user_h, connect):
    new_note(client, user_h, title="A", content="x", tags=["Work/Old"])
    new_note(client, user_h, title="B", content="x", tags=["Home"])
    ai = connect(user_h, labels=["Work"])
    for old, new in (("Home", "Work/Home"), ("Work", "Home"), ("Work", "Job"), ("Work/Old", "Home"), ("Work/Old", "Worker")):
        assert "can only use the labels: Work" in ai.wrong("rename_label", old=old, new=new)
    ai.confirm("rename_label", old="Work/Old", new="Work/New")
    assert "Work/New" in ai("list_labels")
    # Its own label can get longer, never another one: it sees the same notes as before, and no more.
    preview, _ = ai.confirm("rename_label", old="Work", new="Work/Mine")
    assert "limited to it go along: this connection." in preview
    assert "**A**" in ai("list_notes") and "**B**" not in ai("list_notes")
    with app.app_context():
        assert McpGrant.query.one().label_limit == ["Work/Mine"]
        assert {r.summary for r in McpAudit.query.filter_by(outcome="error")} == {"This connection can only use some labels"}


# ---- labels ----------------------------------------------------------------------

def test_a_label_stands_for_what_is_nested_under_it(client, user_h, bob_h, connect):
    for tags in (["Travel/Japan"], ["travel/Italy", "Travel/Italy/Rome"], ["Travel/Japan", "Ideas"], ["仕事/会議"]):
        new_note(client, user_h, title=tags[0], content="x", tags=tags)
    theirs = new_note(client, bob_h, title="Theirs", content="x", tags=["Bobs"])
    share(client, bob_h, theirs, "alice")
    client.patch(f"/api/notes/{theirs['id']}/mine", headers=user_h, json={"tags": ["Travel"]})
    ai = connect(user_h)
    assert ai("list_labels").split("\n") == ["- Ideas (1)", "- Travel (4)", "- Travel/Italy (1)", "- Travel/Italy/Rome (1)",
                                             "- Travel/Japan (2)", "- 仕事 (1)", "- 仕事/会議 (1)"]
    for label, n in (("Travel", 4), ("仕事", 1), ("travel/italy", 1)):
        assert ai("list_notes", label=label).startswith(f"{n} note(s)")
    limited = connect(user_h, labels=["Travel/Japan"])
    assert limited("list_labels").split("\n") == ["- Ideas (1)", "- Travel (2)", "- Travel/Japan (2)"]
    tools = {t["name"]: t for t in rpc(ai.server, ai.token, "tools/list").json()["result"]["tools"]}
    for name in ("search_notes", "list_notes", "list_tasks", "graph_overview", "update_notes_matching"):
        assert "including labels nested under it" in json.dumps(tools[name]["inputSchema"]["properties"]["label"]), name


# ---- locked notes ----------------------------------------------------------------

def test_the_title_of_a_locked_note_is_never_said(app, client, user_h, bob_h, connect):
    """A note locked before notes were encrypted still has its title on the server."""
    n = new_note(client, user_h, title="Biopsy result", content="bad news", tags=["Health"], reminder_at="2031-01-02T09:00:00Z")
    other = new_note(client, user_h, title="Diary", content=f"see [[{n['id']}]]", tags=["Health"])
    share(client, user_h, n, "bob")
    comment = client.post(f"/api/notes/{n['id']}/comments", headers=user_h, json={"body": "bad news"}).get_json()["id"]
    with app.app_context():
        db.session.get(Note, n["id"]).locked = True
        db.session.commit()
    ai = connect(user_h)
    i = n["id"]
    said = [ai("graph_overview"), ai("note_links", note_id=other["id"]), ai.wrong("note_links", note_id=i),
            ai.wrong("get_backlinks", note_id=i), ai("find_note", title="Biopsy"), ai("find_note", title="Locked note"),
            ai("search_notes", query="Biopsy"), ai("search_notes", label="Health"), ai("list_notes"), ai.wrong("get_note", note_id=i),
            ai("get_notes", note_ids=[i]), ai("list_reminders", end="2031-01-10", start="2031-01-01"),
            ai("agenda", start="2031-01-01"), ai("list_labels"), ai.wrong("list_versions", note_id=i),
            ai.wrong("append_to_note", note_id=i, text="x"), ai("set_note_properties", note_ids=[i], pinned=True),
            ai("set_reminder", note_id=i, reminder_at="2031-01-03T09:00:00Z"),
            *ai.confirm("update_notes_matching", label="Health", add_labels=["Doctor"]),
            *ai.confirm("rename_label", old="Health", new="Body"), ai.wrong("share_note", note_id=i, public_link=True),
            *ai.confirm("unshare_note", note_id=i, username="bob"), ai("list_notebooks"), ai.wrong("publish_template", note_id=i),
            ai.wrong("list_comments", note_id=i), ai.wrong("delete_comment", note_id=i, comment_id=comment),
            *ai.confirm("trash_note", note_ids=[i]), ai("list_trash"), ai("restore_from_trash", note_id=i)]
    assert not [text for text in said if "biopsy" in text.lower().replace('titled like "biopsy"', "") or "bad news" in text]


# ---- the activity log ------------------------------------------------------------

WORD = "zebrafish"


def test_the_activity_log_holds_no_words_of_the_user(app, client, admin_h, cards, caplog):  # noqa: F811
    """Every tool, called right and wrong, with one word in every title, text, label, task, name and argument. The same
    goes for the server's own log, as asgi.py sets it up."""
    caplog.set_level(logging.INFO)
    app.config.update(MCP_CALLS_PER_MINUTE=10_000, MCP_WRITES_PER_MINUTE=10_000, MCP_TRASH_PER_HOUR=1000)
    client.post("/api/auth/register", json={"username": WORD, "password": "secret1"})
    other = login(client, WORD, "secret1")
    text = f"# {WORD}\n\n- [ ] {WORD} task\n- [ ] {WORD} second\n\n[[{WORD}]] {WORD} once: only-{WORD}"

    def note(h=admin_h, **more):
        return new_note(client, h, **{"title": f"{WORD} {uuid.uuid4().hex[:6]}", "content": text, "tags": [WORD], **more})["id"]
    n, trashed, template, empty = note(), note(), note(is_template=True), note(content="", title="", tags=[])
    client.delete(f"/api/notes/{trashed}", headers=admin_h)
    listing = client.post("/api/marketplace", headers=other, json={"note_id": note(other), "category": "work"}).get_json()["id"]
    token = client.post("/api/mcp/tokens", headers=admin_h, json={"name": "app", "days": 30, "scopes": list(ALL)}).get_json()["token"]
    initialize(cards, token)
    wait_capable(app)

    def run(tool, **args):
        res = raw_call(cards, token, tool, **args)
        answer = res["content"][0]["text"]
        if "confirm_token=" in answer and not res.get("isError"):
            args["confirm_token"] = token_in(answer)
            answer = raw_call(cards, token, tool, **args)["content"][0]["text"]
        return answer

    version = lambda: int(re.search(r"version (\d+)", run("list_versions", note_id=n)).group(1))  # noqa: E731
    comment = lambda: int(re.search(r"Comment (\d+)", run("add_comment", note_id=n, body=WORD, quote=WORD)).group(1))  # noqa: E731
    line = f"- [ ] {WORD} task"
    right = [
        ("search_notes", {"query": WORD, "label": WORD}), ("list_notes", {"label": WORD}), ("get_note", {"note_id": n}),
        ("get_notes", {"note_ids": [n, template]}), ("find_note", {"title": WORD}), ("list_labels", {}),
        ("get_backlinks", {"note_id": n}), ("note_links", {"note_id": n}), ("graph_overview", {"label": WORD}),
        ("agenda", {}), ("list_tasks", {"label": WORD, "query": WORD}), ("list_reminders", {}),
        ("list_comments", {"note_id": n}), ("list_templates", {}), ("list_trash", {}), ("list_notebooks", {}),
        ("browse_marketplace", {"query": WORD}), ("get_marketplace_template", {"template_id": listing}),
        ("create_note", {"title": WORD, "content": WORD, "labels": [WORD], "template_id": template}),
        ("append_to_note", {"note_id": n, "text": WORD, "under_heading": WORD}),
        ("replace_in_note", {"note_id": n, "find": f"only-{WORD}", "replace": WORD}), ("list_versions", {"note_id": n}),
        ("update_task", {"note_id": n, "text": f"{WORD} second", "due": "2026-12-30"}),
        ("set_note_properties", {"note_ids": [n], "add_labels": [f"{WORD}/a"], "color": "red"}),
        ("update_notes_matching", {"query": WORD, "add_labels": [f"{WORD}/b"]}),
        ("set_reminder", {"note_id": n, "reminder_at": "2031-01-02T09:00:00Z"}),
        ("ui_open_note", {"note_id": n}), ("ui_list_notes", {"query": WORD}), ("ui_agenda", {"start": "2026-12-26", "end": "2026-12-30"}),
        ("ui_toggle_task", {"note_id": n, "line": 2, "text": line, "checked": True}),
        ("ui_set_task_due", {"note_id": n, "line": 2, "text": line.replace("[ ]", "[x]"), "due": "2026-12-31"}),
        ("ui_add_task", {"text": WORD}), ("ui_set_reminder", {"note_id": n, "reminder_at": None}),
        ("rename_label", {"old": f"{WORD}/b", "new": f"{WORD}/c"}), ("restore_from_trash", {"note_id": trashed}),
        ("install_template", {"template_id": listing}), ("trash_note", {"note_ids": [trashed]}),
        ("share_note", {"note_id": n, "username": WORD, "public_link": True}),
        ("unshare_note", {"note_id": n, "username": WORD, "public_link": True}),
        ("publish_notebook", {"label": WORD, "title": WORD, "description": WORD, "slug": WORD}),
        ("create_note", {"title": f"public {WORD}", "labels": [WORD]}),
        ("set_note_properties", {"note_ids": [empty], "add_labels": [WORD]}), ("publish_template", {"note_id": n, "description": WORD}),
        ("upload_image", {"data_base64": PNG, "filename": f"{WORD}.png"}),
    ]
    for tool, args in right:
        run(tool, **args)
    shown = re.search(r"updated_at: (\S+)", run("get_note", note_id=n)).group(1)
    run("update_note", note_id=n, title=WORD, content=text, expected_updated_at=shown)
    run("update_note", note_id=n, title=WORD, content="x", expected_updated_at=shown)  # an edit conflict
    run("get_version", note_id=n, version_id=version())
    run("restore_version", note_id=n, version_id=version())
    run("resolve_comment", note_id=n, comment_id=comment())
    run("delete_comment", note_id=n, comment_id=comment())
    with app.app_context():
        book = Notebook.query.one().id
    run("update_notebook", notebook_id=book, title=WORD, slug=f"{WORD}-2")
    run("unpublish_notebook", notebook_id=book)
    tools = {t["name"]: t["inputSchema"]["properties"] for t in rpc(cards, token, "tools/list").json()["result"]["tools"]}
    with app.app_context():
        worked = {r.tool for r in McpAudit.query.filter(McpAudit.outcome == "ok")}
        assert worked == set(tools)  # a new tool belongs in the calls above
        assert {r.tool for r in McpAudit.query.filter_by(outcome="confirm")} == {
            name for name, args in tools.items() if "confirm_token" in args}

    def marked(value):
        if isinstance(value, list):
            return [marked(v) for v in value]
        fixed = not isinstance(value, str) or value.startswith("$") or value == NO_NOTE
        return value if fixed else f"{value} {WORD}"
    ids = {"$NOTE": n, "$EMPTY": empty}
    for tool, cases in BAD.items():
        for args in (*cases, *({k: marked(v) for k, v in args.items()} for args in cases)):
            run(tool, **json.loads(re.sub(r"\$\w+", lambda m: ids[m.group()], json.dumps(args))))
    for tool, args in (("ui_toggle_task", {"note_id": n, "line": 2, "text": f"{WORD}?", "checked": True}),
                       ("append_to_note", {"note_id": n, "text": "x", "under_heading": f"no {WORD}"}),
                       ("update_task", {"note_id": n, "text": f"no {WORD}", "done": True}),
                       ("set_note_properties", {"note_ids": [n, trashed], "add_labels": [WORD]})):
        run(tool, **args)
    limited = client.post("/api/mcp/tokens", headers=admin_h, json={"name": "app", "days": 30, "scopes": list(ALL),
                                                                    "label_limit": [WORD]}).get_json()["token"]
    for tool, args in (("rename_label", {"old": WORD, "new": "x"}), ("publish_notebook", {"label": "x"}),
                       ("set_note_properties", {"note_ids": [template], "remove_labels": [WORD]})):
        assert WORD in raw_call(cards, limited, tool, **args)["content"][0]["text"]
    with app.app_context():
        rows = McpAudit.query.all()
        assert len([r for r in rows if r.outcome == "error"]) > 60
        stored = [{c.name: str(getattr(r, c.name)) for c in McpAudit.__table__.columns} for r in rows]
        assert not [r for r in stored if WORD in json.dumps(r).lower()]
        # Which notes it was is there for all of them to be looked up, a preview included.
        for tool in ("update_notes_matching", "publish_notebook", "rename_label", "publish_template", "trash_note"):
            assert all(r.note_ids for r in rows if r.tool == tool and r.outcome in ("ok", "confirm")), tool
        assert all(r.note_ids for r in rows if r.summary in ("No such heading", "No such checklist item"))
    # A label read as a resource has its name in the address.
    assert client.put("/api/mcp/settings", headers=admin_h, json={"enabled": False}).status_code == 200
    assert "turned off" in rpc(cards, token, "resources/read", {"uri": f"label://{WORD}"}).json()["error"]["message"]
    lines = [r.getMessage() + (r.exc_text or "") for r in caplog.records]
    assert any("error='No such heading'" in line for line in lines) and not [line for line in lines if WORD in line.lower()]


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


def test_errors_that_quote_something_have_a_neutral_reason():
    """The activity log keeps a ToolError as it is, so one that says more than fixed words, numbers and our own names has
    to be a Refused, which says what to log instead."""
    ours = {"len", "map", "str", "count", "total", "found", "limited", "scope", "problem", "message", "module_id", "modules",
            "what", "field", "t", "tk", "e", "name", "wrong", "has", "k", "not_allowed", "_item_lines"}  # name to k: app.py, before anything is logged
    for path in Path(mcp_server.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ToolError":
                used = {n.id for arg in node.args for n in ast.walk(arg) if isinstance(n, ast.Name)}
                assert not {u for u in used - ours if not u.isupper()}, f"{path.name}:{node.lineno}"
