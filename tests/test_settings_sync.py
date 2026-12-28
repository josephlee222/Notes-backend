"""A note's settings (pin, archive, colour, labels, reminder, template, trash): what several devices change apart from
each other all counts, whatever their clocks say."""
import uuid
from datetime import timedelta

import pytest

from app import repeat
from app.extensions import db
from app.locked import text_hash
from app.models import Note, NoteCollaborator, User, iso, utcnow
from app.utils import parse_dt

from .test_live import Ed, _reg
from .test_saves import at_once

NONE = {"pinned": False, "archived": False, "color": None, "tags": [], "reminder_at": None, "reminder_repeat": None,
        "is_template": False, "deleted": False}


def at(seconds=0):
    return iso(utcnow() + timedelta(seconds=seconds))


class Device:
    """A device as the web app is one: it keeps the note as the server last gave it, and sends what it holds now."""

    def __init__(self, client, h, note_id=None, clock=0):
        self.c, self.h, self.clock, self.note_id = client, h, clock, note_id
        if note_id:
            self.pull()

    def pull(self):
        r = self.c.get(f"/api/notes/{self.note_id}", headers=self.h)
        assert r.status_code == 200, r.get_json()
        return self.stored(r.get_json())

    def stored(self, note):
        self.note_id, self.base, self.now = note["id"], note, dict(note)
        return note

    def set(self, **fields):
        self.now.update(fields, updated_at=at(self.clock), settings_at=at(self.clock))
        return self

    def write(self, **fields):
        self.now.update(fields, updated_at=at(self.clock), edited_at=at(self.clock))
        return self

    def settings(self):
        keys = NONE if self.base["permission"] == "owner" else list(NONE)[:6]
        return {k: self.now[k] for k in keys}

    def body(self):
        n, b = self.now, self.base
        out = {"id": self.note_id, "title": n["title"], "content": n["content"], "base_title": b["title"],
               "base_content": b["content"], "updated_at": n["updated_at"], "edited_at": n["edited_at"],
               **self.settings(), "base_settings": {k: b[k] for k in self.settings()}}
        if "settings_at" in n:
            out["settings_at"] = n["settings_at"]
        if b["permission"] == "owner":
            out |= {"locked": n["locked"], "encrypted": n["encrypted"], "folder": None}
            if b["encrypted"]:
                del out["base_title"], out["base_content"]
                out["base_encrypted"] = text_hash(b["encrypted"])
        return out

    def put(self, status=200, keep=True, **extra):
        r = self.c.put(f"/api/notes/{self.note_id}", headers=self.h, json={**self.body(), **extra})
        assert r.status_code == status, r.get_json()
        return self.stored(r.get_json()) if status == 200 and keep else r.get_json()

    def item(self):
        mine, had = self.settings(), {k: self.base[k] for k in self.settings()}
        changed = [k for k in mine if mine[k] != had[k]]
        if "reminder_at" in changed or "reminder_repeat" in changed:  # (one setting in two columns)
            changed = [*dict.fromkeys([*changed, "reminder_at", "reminder_repeat"])]
        return {"id": self.note_id, "settings_at": self.now.get("settings_at"), **{k: mine[k] for k in changed},
                "base_settings": {k: had[k] for k in changed}}

    def settle(self):
        """The same through POST /notes/settings."""
        d = post(self.c, self.h, [self.item()])
        assert d["errors"] == [], d
        [got] = d["notes"]
        return self.stored({**self.base, **got})


def post(client, h, items, status=200):
    r = client.post("/api/notes/settings", headers=h, json={"items": items})
    assert r.status_code == status, r.get_json()
    return r.get_json()


def make(client, h, **fields):
    r = client.put(f"/api/notes/{uuid.uuid4()}", headers=h, json={"title": "T", "content": "one\ntwo\nthree", **fields})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


def share(client, h, nid, name, permission="edit"):
    r = client.post(f"/api/notes/{nid}/collaborators", headers=h, json={"username": name, "permission": permission})
    assert r.status_code == 201


@pytest.fixture()
def two(client, user_h):
    """The phone and the laptop of one person, with a note both know."""
    def pair(phone=0, laptop=0, **fields):
        nid = make(client, user_h, **fields)
        return Device(client, user_h, nid, phone), Device(client, user_h, nid, laptop)
    return pair


@pytest.fixture(params=["put", "settle"])
def way(request):
    """A change of settings goes up with the whole note, or on its own through /notes/settings."""
    return lambda device: getattr(device, request.param)()


CLOCKS = [(0, 0), (-600, 0), (0, -600), (600, 0), (0, 600)]


def test_two_devices_that_each_changed_something_else(two, way):
    for clocks in CLOCKS:
        phone, laptop = two(*clocks)
        phone.set(pinned=True, reminder_at="2030-01-01T09:00:00Z", tags=["Health"])
        laptop.set(archived=True, color="red", is_template=True)
        way(phone)
        way(laptop)
        n = phone.pull()
        assert {k: n[k] for k in NONE} == {
            "pinned": True, "reminder_at": "2030-01-01T09:00:00Z", "reminder_repeat": None, "tags": ["Health"], "archived": True, "color": "red",
            "is_template": True, "deleted": False}, clocks


def test_typing_never_undoes_settings_from_elsewhere_and_the_other_way_round(two):
    for clocks in CLOCKS:
        phone, laptop = two(*clocks)
        phone.set(pinned=True, reminder_at="2030-01-01T09:00:00Z", tags=["Health"], color="red").put()
        n = laptop.write(content="one\ntwo\nthree about friday").put()
        assert (n["pinned"], n["tags"], n["color"], n["reminder_at"]) == (
            True, ["Health"], "red", "2030-01-01T09:00:00Z"), clocks
        # Now the text is newer than what the phone knows.
        n = phone.set(pinned=False, tags=["Health", "Doctor"]).put()
        assert (n["pinned"], n["tags"], n["content"]) == (
            False, ["Health", "Doctor"], "one\ntwo\nthree about friday"), clocks


def test_text_and_settings_of_one_edit_both_count_when_both_changed_elsewhere(two):
    phone, laptop = two(tags=["a"])
    phone.write(content="ONE\ntwo\nthree").set(tags=["a", "b"], pinned=True)
    laptop.write(content="one\ntwo\nTHREE").set(tags=["c"]).put()
    n = phone.put()
    assert (n["content"], n["tags"], n["pinned"]) == ("ONE\ntwo\nTHREE", ["c", "b"], True)


LABELS = [  # was, changed here, changed there, together
    ([], ["a"], ["b"], ["a", "b"]),                                    # both added one
    (["x"], ["x", "Trip"], ["x", "trip"], ["x", "Trip"]),              # the same one: the first spelling
    (["a", "b"], ["b"], ["a", "b", "c"], ["b", "c"]),                  # one removed, one added
    (["work", "b"], ["Work", "b"], ["b"], ["b"]),                      # respelled there, removed here
    (["work", "b"], ["b"], ["Work", "b"], ["b"]),                      # and the other way round: gone is gone
    (["work", "b"], ["work"], ["Work", "b"], ["Work"]),                # respelled here, another removed there
    (["straße", "ärger"], ["straße"], ["straße", "Ärger", "仕事"], ["straße", "仕事"]),
    (["a", "b"], ["a", "b"], ["x", "b"], ["x", "b"]),                  # a rename keeps its place when nothing else happened
    (["a", "b"], ["a", "b", "c"], ["x", "b"], ["b", "c", "x"]),
]


def test_labels_changed_on_two_devices(two, way):
    for was, first, second, both in LABELS:
        phone, laptop = two(tags=was)
        phone.set(tags=first).put()
        laptop.set(tags=second)
        assert way(laptop)["tags"] == both, (was, first, second)


def test_labels_stay_within_the_limits(two, way):
    phone, laptop = two()
    phone.set(tags=[f"p{i}" for i in range(40)]).put()
    laptop.set(tags=[f"l{i}" for i in range(40)] + ["x" * 300])
    tags = way(laptop)["tags"]
    assert len(tags) == 50 and tags[:40] == [f"p{i}" for i in range(40)] and tags[40] == "l0"


def test_the_later_change_of_a_colour_or_reminder_wins(two, way):
    for field, one, other in (("color", "red", "blue"), ("color", "red", None),
                              ("reminder_at", "2030-01-01T09:00:00Z", "2031-01-01T09:00:00Z")):
        for later_first in (True, False):
            phone, laptop = two(color="amber")
            phone.now.update({"settings_at": at(-60), field: one})
            laptop.now.update({"settings_at": at(-30), field: other})
            for device in (laptop, phone) if later_first else (phone, laptop):
                way(device)
            assert phone.pull()[field] == other, (field, other, later_first)


def test_a_clock_that_is_ahead_does_not_win_for_ever(two, way):
    phone, laptop = two(phone=86400)
    phone.set(color="red")
    way(phone)
    laptop.set(color="blue")
    laptop.now["settings_at"] = at(1)
    assert way(laptop)["color"] == "blue"


def test_an_earlier_change_of_something_else_does_not_make_the_settings_older(two, way):
    phone, laptop = two(color="amber")
    third = Device(phone.c, phone.h, phone.note_id)
    for d, seconds, change in ((phone, -30, {"color": "red"}), (laptop, -90, {"pinned": True}), (third, -60, {"color": "blue"})):
        d.now.update(change, settings_at=at(seconds))
        way(d)
    assert third.pull()["color"] == "red" and third.now["pinned"]


def test_a_later_change_of_something_else_does_not_make_a_colour_or_reminder_later(two, way):
    for field, first, second in (("reminder_at", "2030-01-01T09:00:00Z", "2030-01-02T09:00:00Z"), ("color", "red", None)):
        for other in ({"pinned": True}, {"tags": ["Health"]}, {"archived": True}, {"is_template": True}):
            phone, laptop = two(color="amber")
            phone.now.update({field: second, "settings_at": at(-60)})  # offline, after what the laptop sets first
            for seconds, change in ((-90, {field: first}), (-30, other)):
                laptop.now.update(change, settings_at=at(seconds))
                way(laptop)
            n = way(phone)
            assert n[field] == second and {k: n[k] for k in other} == other, (field, other)


def test_a_colour_set_and_taken_off_and_set_again_before_the_server_heard_of_it(two, way):
    """The base is red then, as that may have arrived without its answer. Nobody else changed the colour."""
    phone, laptop = two()
    way(laptop.set(pinned=True))
    phone.base["color"] = "red"
    phone.now.update(color="green", settings_at=at(-30))
    assert way(phone)["color"] == "green"


def test_the_same_change_sent_twice(two, way):
    """The first answer never arrived."""
    phone, laptop = two(tags=["a"])
    phone.set(pinned=True, tags=["a", "b"], reminder_at="2030-01-01T09:00:00Z", deleted=True)
    first = phone.put(keep=False)
    assert way(phone)["tags"] == ["a", "b"] and phone.now["pinned"] and phone.now["deleted"]
    assert phone.now["updated_at"] == first["updated_at"]  # nothing changed the second time


def test_an_edit_that_changes_nothing_leaves_the_note_alone(two, client, user_h):
    phone, laptop = two(tags=["a"], reminder_at="2030-01-01T09:00:00.123456Z")
    since = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    before = phone.base["updated_at"]
    # The same time written in another way is the same time.
    phone.now.update(updated_at=at(), reminder_at="2030-01-01T10:00:00.123456+01:00")
    assert phone.put()["updated_at"] == before
    assert client.get(f"/api/notes?since={since}", headers=user_h).get_json()["notes"] == []


def test_a_change_moves_the_note_on_by_the_servers_clock(two, way):
    phone, _ = two(phone=-600)
    before = phone.base["updated_at"]
    now = at()
    n = way(phone.set(pinned=True))
    assert n["updated_at"] >= now > before


def test_a_note_trashed_on_one_device_and_edited_on_another(two, way):
    phone, laptop = two()
    phone.set(deleted=True)
    assert way(phone)["deleted_at"]
    n = laptop.write(content="one\ntwo\nthree\nfour").put()
    assert n["deleted"] and n["content"] == "one\ntwo\nthree\nfour"  # still in Trash, with the words
    laptop.set(deleted=False)
    n = way(laptop)
    assert not n["deleted"] and n["deleted_at"] is None


@pytest.mark.parametrize("typed", [0, -60])  # after the note's last edit, or before it and only heard of now
def test_a_note_written_in_while_in_trash_stays_there_for_its_full_time(app, two, way, typed):
    phone, laptop = two(content="one\n", edited_at=at(-600), updated_at=at(-600))
    phone.now.update(content="one\nphone\n", edited_at=at(-30), updated_at=at(-30))
    phone.put()
    phone.set(deleted=True).put()
    long_ago = utcnow() - timedelta(days=29)
    with app.app_context():
        db.session.get(Note, phone.note_id).deleted_at = long_ago
        db.session.commit()
    phone.pull()
    assert way(phone.set(pinned=True))["deleted_at"] == iso(long_ago)
    before = at()
    laptop.now.update(content="laptop\none\n", edited_at=at(typed), updated_at=at(typed))
    n = laptop.put(keep=False)
    # The same time on both says that words went in there, also when the first answer got lost.
    assert n["deleted_at"] == n["edited_at"] >= before and n["content"] == "laptop\none\nphone\n"
    assert laptop.put(keep=False) == n == phone.pull()


def test_words_that_were_there_before_the_note_went_to_trash_did_not_go_in_there(two, way):
    """Their answer got lost, so the laptop sends them again once the phone has read them and deleted the note."""
    phone, laptop = two()
    laptop.write(content="one\ntwo\nthree\nfour").put(keep=False)
    phone.pull()
    way(phone.set(deleted=True))
    n = laptop.put(keep=False)
    assert n == phone.pull() and n["deleted_at"] > n["edited_at"]


def test_a_new_pin_does_not_keep_a_locked_note_in_trash(app, client, user_h, two):
    """All locked notes are encrypted anew then. Nobody wrote in them."""
    phone, _ = two()
    phone.now.update(title="", content="", locked=True, encrypted="E1")
    phone.put()
    when = phone.set(deleted=True).put()["deleted_at"]
    phone.now.update(encrypted="E2", updated_at=at())
    n = phone.put()
    assert n["deleted_at"] == when > n["edited_at"]
    n = phone.write(encrypted="E3").put()
    assert n["deleted_at"] == n["edited_at"] > when


def test_the_time_a_note_went_to_trash_stays(two, way):
    phone, laptop = two()
    when = phone.set(deleted=True).put()["deleted_at"]
    laptop.set(deleted=True, pinned=True)
    n = way(laptop)
    assert n["deleted_at"] == when and n["pinned"]


def test_a_new_reminder_rings_again(app, two, way):
    phone, laptop = two(reminder_at="2030-01-01T09:00:00Z")
    with app.app_context():
        db.session.get(Note, phone.note_id).reminder_sent_at = utcnow()
        db.session.commit()
    phone.pull()
    assert phone.base["reminder_sent"]
    phone.set(pinned=True)
    assert way(phone)["reminder_sent"]
    laptop.set(reminder_at="2031-01-01T09:00:00Z")
    assert not way(laptop)["reminder_sent"]


def test_the_owner_sets_something_while_someone_types(two, way):
    phone, _ = two()
    bob_h = _reg(phone.c, "bob")
    share(phone.c, phone.h, phone.note_id, "bob")
    bob = Ed(phone.c, bob_h, phone.note_id)
    bob.poll()
    for typed, change in (("a ", {"pinned": True, "tags": ["trip"]}), ("b ", {"deleted": True})):
        phone.set(**change)
        phone.now["updated_at"] = phone.now["settings_at"] = at(-7200)  # hours ago, on a device that was offline
        bob.type(0, typed)
        bob.poll()
        way(phone)
        if "deleted" not in change:
            bob.type(0, "more ")
            bob.poll()
        n = phone.pull()
        assert {k: n[k] for k in change} == change
    assert n["content"] == "b more a one\ntwo\nthree"


def test_pinning_a_note_whose_text_a_live_session_carries(two):
    """The app leaves the text out then."""
    phone, laptop = two()
    body = phone.set(pinned=True).body()
    laptop.write(content="typed on").put()
    for k in ("title", "content", "base_title", "base_content"):
        del body[k]
    r = phone.c.put(f"/api/notes/{phone.note_id}", headers=phone.h, json=body).get_json()
    assert r["pinned"] and r["content"] == "typed on"


@pytest.mark.parametrize("permission", ["edit", "view"])
def test_a_collaborators_settings_are_their_own(app, client, user_h, two, permission):
    owner, _ = two(tags=["Work"], color="amber")
    nid = owner.note_id
    bob_h = _reg(client, "bob")
    share(client, user_h, nid, "bob", permission)
    a, b = Device(client, bob_h, nid), Device(client, bob_h, nid)
    server_time = client.get("/api/notes", headers=user_h).get_json()["server_time"]
    before = owner.pull()
    assert a.base["tags"] == [] and not a.base["pinned"]
    assert a.set(pinned=True, tags=["Mine"]).settle()["tags"] == ["Mine"]
    got = b.set(tags=["Read"], color="blue").settle()
    assert (got["pinned"], got["tags"], got["color"]) == (True, ["Mine", "Read"], "blue")
    # Nothing of it is the owner's business.
    after = owner.pull()
    assert {**after, "collaborator_count": 1} == {**before, "collaborator_count": 1}
    assert client.get(f"/api/notes?since={server_time}", headers=user_h).get_json()["notes"] == []
    assert [n["tags"] for n in client.get(f"/api/notes?since={server_time}", headers=bob_h).get_json()["notes"]] == [["Mine", "Read"]]
    # Trash and templates are.
    for field in ("deleted", "is_template"):
        d = post(client, bob_h, [{"id": nid, field: True, "pinned": False, "base_settings": {field: False, "pinned": True}}])
        assert [e["status"] for e in d["errors"]] == [403] and d["notes"] == []
    assert a.pull()["pinned"] and not owner.pull()["deleted"]
    if permission == "edit":
        n = a.write(content="one\ntwo\nthree, says bob").set(archived=True).put()
        assert n["archived"] and not n["is_template"] and n["tags"] == ["Mine", "Read"]
        assert owner.pull()["content"].endswith("says bob") and not owner.base["archived"]
        assert a.put(403, base_settings={**a.body()["base_settings"], "deleted": False}, deleted=True)["error"]
        # The owner trashes it: bob's own settings are still his to change, and don't bring it back.
        owner.set(deleted=True).put()
        assert a.set(archived=False).put()["deleted"]


def test_a_locked_note_pinned_offline(two, way):
    phone, laptop = two()
    laptop.now.update(title="", content="", locked=True, encrypted="E1")
    laptop.put()
    laptop.write(encrypted="E2").put()
    phone.pull()
    laptop.write(encrypted="E3").put()
    phone.set(pinned=True, tags=["Diary"])
    if phone.put(409)["code"] == "note_conflict":  # with the whole note: its text is not the server's
        assert phone.settle()["pinned"]            # the settings alone need no key
    n = laptop.set(color="red")
    n = way(laptop)
    assert (n["pinned"], n["tags"], n["color"]) == (True, ["Diary"], "red")
    assert laptop.pull()["encrypted"] == "E3"


def test_pinned_where_the_lock_is_not_known_yet(two):
    phone, laptop = two()
    laptop.now.update(title="", content="", locked=True, encrypted="E1")
    laptop.put()
    phone.now["updated_at"] = at(-60)
    phone.now["pinned"] = True
    n = phone.put()
    assert n["pinned"] and n["encrypted"] == "E1" and n["locked"] and n["content"] == ""


def test_a_web_app_from_before_beside_a_new_one(two, client, user_h):
    """It sends every setting as it has it, without saying what they were: as today, its edit counts whole when it is
    newer than the note, and not at all when it isn't."""
    new, old = two(tags=["a"])
    put = lambda seconds, **f: client.put(f"/api/notes/{old.note_id}", headers=user_h, json={  # noqa: E731
        k: v for k, v in {**old.body(), "updated_at": at(seconds), **f}.items()
        if k not in ("base_settings", "settings_at", "edited_at")}).get_json()
    n = put(5, tags=["a", "b"], pinned=True)
    assert n["tags"] == ["a", "b"] and n["pinned"]
    # What the new one did in the meantime is merged with that...
    n = new.set(tags=["a", "c"], archived=True).put()
    assert (n["tags"], n["pinned"], n["archived"]) == (["a", "b", "c"], True, True)
    # ...and isn't undone by an older edit from the old one, whose text still counts.
    n = put(-60, content="one\ntwo\nthree\nfour", tags=[], pinned=False)
    assert (n["tags"], n["pinned"], n["archived"], n["content"]) == (["a", "b", "c"], True, True, "one\ntwo\nthree\nfour")


def test_a_title_changed_offline_is_not_dropped(two):
    phone, laptop = two()
    laptop.write(content="one\ntwo\nthree\nfour").put()
    body = {**phone.body(), "title": "New name", "updated_at": at(-60), "edited_at": at(-60)}
    old = {k: v for k, v in body.items() if k not in ("base_settings", "edited_at")}
    for b in (old, body):
        r = phone.c.put(f"/api/notes/{phone.note_id}", headers=phone.h, json=b).get_json()
        assert r["title"] == "New name" and r["content"] == "one\ntwo\nthree\nfour"
        laptop.write(title="T").put()
    # Named on both: the later name stays.
    laptop.write(title="Laptop's").put()
    assert phone.c.put(f"/api/notes/{phone.note_id}", headers=phone.h, json=body).get_json()["title"] == "Laptop's"


def test_an_offline_edit_that_arrives_twice_is_merged_once(two):
    phone, laptop = two(content="- milk\n- eggs")
    laptop.write(content="- milk (2)\n- eggs").put()
    phone.write(content="- milk, bread\n- eggs")
    phone.now["updated_at"] = at(-60)
    first = phone.put(keep=False)
    assert phone.put(keep=False)["content"] == first["content"] and "bread" in first["content"] and "(2)" in first["content"]


def test_settings_of_a_note_the_server_does_not_have(client, user_h):
    """Never an empty note: a device with the note sends all of it when it hears 404."""
    nid = str(uuid.uuid4())
    settings = {"pinned": True, "base_settings": {"pinned": False}, "updated_at": at()}
    for body in (settings, {**settings, "locked": False, "encrypted": None, "folder": None}, {}):
        assert client.put(f"/api/notes/{nid}", headers=user_h, json=body).status_code == 404
        assert client.patch(f"/api/notes/{nid}", headers=user_h, json=body).status_code == 404
    # With its text it is a new note, and all of it counts.
    r = client.put(f"/api/notes/{nid}", headers=user_h, json={"title": "", "content": "", **NONE, "color": "red", "tags": ["a"],
                                                              "base_settings": {**NONE, "color": "red"}})
    assert r.status_code == 201 and r.get_json()["color"] == "red" and r.get_json()["tags"] == ["a"]
    r = client.put(f"/api/notes/{uuid.uuid4()}", headers=user_h, json={"encrypted": "E1", "locked": True})
    assert r.status_code == 201


def test_errors_are_per_note(app, client, user_h):
    bob_h = _reg(client, "bob")
    mine, erased, theirs = make(client, user_h), make(client, user_h), make(client, bob_h)
    client.delete(f"/api/notes/{erased}/permanent?trashed=1", headers=user_h)
    pin = {"pinned": True, "base_settings": {"pinned": False}}
    d = post(client, user_h, [{"id": theirs, **pin}, {"id": erased, **pin}, {"id": "nonsense", **pin}, {**pin},
                              {"id": mine, "tags": "x", "base_settings": {}}, {"id": mine, "reminder_at": "soon"},
                              {"id": mine.upper(), **pin}])
    assert [(e["id"], e["status"]) for e in d["errors"]] == [
        (theirs, 404), (erased, 410), ("nonsense", 404), (None, 404), (mine, 400), (mine, 400)]
    assert all(e["error"] for e in d["errors"])
    [n] = d["notes"]
    assert set(n) == {"id", "updated_at", "edited_at", "deleted_at", "reminder_sent", *NONE}
    whole = client.get(f"/api/notes/{mine}", headers=user_h).get_json()
    assert whole["pinned"] and {k: whole[k] for k in n} == n
    # An item says all it has to say itself; without a base what it sends is taken.
    assert post(client, user_h, [{"id": mine, "tags": ["a"]}])["notes"][0]["tags"] == ["a"]


def test_an_odd_old_reminder_is_no_reason_to_refuse_the_rest(app, two):
    """From before years were checked."""
    phone, laptop = two()
    with app.app_context():
        db.session.get(Note, phone.note_id).reminder_at = utcnow().replace(year=26)
        db.session.commit()
    phone.pull(), laptop.pull()
    assert phone.base["reminder_at"].startswith("0026")
    n = phone.write(content="one").put()
    assert n["content"] == "one" and n["reminder_at"] == phone.base["reminder_at"]
    phone.set(reminder_at="2030-01-01T09:00:00Z").put()
    n = laptop.write(title="Two").put()  # the laptop still has the odd one
    assert n["title"] == "Two" and n["reminder_at"] == "2030-01-01T09:00:00Z"
    laptop.base["reminder_at"] = "0026-05-05T00:00:00Z"
    assert laptop.set(reminder_at="2031-01-01T09:00:00Z").put()["reminder_at"] == "2031-01-01T09:00:00Z"


def test_what_a_request_may_hold(client, user_h):
    nid = make(client, user_h)
    for items in (None, {}, "x", [1], [None]):
        post(client, user_h, items, 400)
    assert post(client, user_h, []) == {"notes": [], "errors": []}
    post(client, user_h, [{"id": nid, "pinned": True}] * 501, 413)
    assert not client.get(f"/api/notes/{nid}", headers=user_h).get_json()["pinned"]


def test_many_notes_take_few_queries(app, client, user_h):
    from sqlalchemy import event

    bob_h = _reg(client, "bob")
    ids = [make(client, user_h, title=f"n{i}") for i in range(30)]
    for nid in ids[:5]:
        share(client, user_h, nid, "bob", "view")

    def queries(h, items):
        seen = []
        with app.app_context():
            listen = lambda conn, cur, statement, *a: seen.append(statement)  # noqa: E731
            event.listen(db.engine, "before_cursor_execute", listen)
            try:
                assert post(client, h, items)["errors"] == []
            finally:
                event.remove(db.engine, "before_cursor_execute", listen)
        return len(seen)

    label = [{"id": nid, "tags": ["x"], "base_settings": {"tags": []}} for nid in ids]
    assert queries(user_h, label) <= queries(user_h, [{**label[0], "tags": ["y"]}]) + 1
    assert queries(bob_h, label[:5]) <= 9


def test_labels_added_in_the_same_moment(app, client, user_h):
    for i in range(8):
        nid = make(client, user_h)
        add = lambda tag: {"tags": [tag], "base_settings": {"tags": []}}  # noqa: E731
        at_once(app, [
            lambda c: c.post("/api/notes/settings", headers=user_h, json={"items": [{"id": nid, **add("a")}]}),
            lambda c: c.post("/api/notes/settings", headers=user_h, json={"items": [{"id": nid, **add("b")}]}),
            lambda c: c.put(f"/api/notes/{nid}", headers=user_h, json=add("c"))])
        assert sorted(client.get(f"/api/notes/{nid}", headers=user_h).get_json()["tags"]) == ["a", "b", "c"]


def test_listeners_hear_of_settings_as_of_any_change(client, user_h, monkeypatch):
    from app import note_events

    a, b = make(client, user_h), make(client, user_h)
    heard = []
    monkeypatch.setattr(note_events, "_after", [heard.extend])
    post(client, user_h, [{"id": a, "pinned": True, "base_settings": {"pinned": False}},
                          {"id": b, "deleted": True, "base_settings": {"deleted": False}}])
    assert {(c.note_id, c.kind) for c in heard} == {(a, "updated"), (b, "deleted")}
    heard.clear()
    post(client, user_h, [{"id": a, "pinned": True, "base_settings": {"pinned": False}}])
    assert heard == []


def test_settings_changed_on_the_server_count_as_changed_now(app, client, user_h, two):
    """By an AI app or a module: an older colour from a device that was offline doesn't replace it."""
    from app.services import notes as svc

    phone, _ = two(color="amber")
    phone.set(color="red")
    phone.now["settings_at"] = at(-60)
    with app.app_context():
        svc.organise(User.query.filter_by(username="alice").one(), [db.session.get(Note, phone.note_id)], {"color": "blue"})
    assert phone.settle()["color"] == "blue"
    with app.app_context():
        assert db.session.get(Note, phone.note_id).settings_at > utcnow() - timedelta(seconds=30)
        assert NoteCollaborator.query.count() == 0


# ---- reminders that repeat ----

DAILY = "FREQ=DAILY;DTSTART=20300101T090000;TZID=UTC"
WEEKLY = "FREQ=WEEKLY;BYDAY=TU;DTSTART=20300101T090000;TZID=UTC"
FIRST, SECOND = "2030-01-01T09:00:00Z", "2030-01-02T09:00:00Z"


@pytest.fixture
def clock(monkeypatch):
    """Sets the server's clock, and the devices' with it."""
    def set_to(text):
        monkeypatch.setattr("app.notes.utcnow", lambda: parse_dt(text))
        monkeypatch.setitem(globals(), "at", lambda seconds=0: iso(parse_dt(text) + timedelta(seconds=seconds)))
    return set_to


def rings(app, nid, when):
    """What the worker does when a repeating reminder rings: on to its next time."""
    with app.app_context():
        note = db.session.get(Note, nid)
        note.reminder_at = repeat.next_time(repeat.parse(note.reminder_repeat), parse_dt(when))
        note.synced_at = utcnow()
        db.session.commit()


def test_a_repeating_reminder_set_changed_and_taken_away(two, way):
    phone, laptop = two()
    phone.set(reminder_at=FIRST, reminder_repeat=DAILY)
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == (FIRST, DAILY, False)
    laptop.pull()
    laptop.set(reminder_repeat=None)
    n = way(laptop)
    assert (n["reminder_at"], n["reminder_repeat"]) == (FIRST, None)
    laptop.set(reminder_repeat=WEEKLY)
    way(laptop)
    laptop.set(reminder_at=None)  # by an app that knows no rules, or by a module
    n = way(laptop)
    assert (n["reminder_at"], n["reminder_repeat"]) == (None, None)


def test_a_reminder_that_rang_meanwhile_was_not_changed_by_anyone(app, two, way, clock):
    clock("2030-01-01T08:00:00Z")
    phone, laptop = two(reminder_at=FIRST, reminder_repeat=DAILY)
    for device, change, then in ((phone, {"pinned": True}, (SECOND, DAILY)), (laptop, {"reminder_at": None}, (None, None))):
        device.set(**change)  # offline, before it rings
        rings(app, device.note_id, FIRST)
        clock("2030-01-01T10:00:00Z")
        n = way(device)
        assert (n["reminder_at"], n["reminder_repeat"]) == then, change


def test_a_change_made_before_it_rang_does_not_ring_twice(app, two, way, clock):
    clock("2030-01-01T08:00:00Z")
    phone, laptop = two(reminder_at=FIRST, reminder_repeat=DAILY)
    phone.set(reminder_repeat=WEEKLY)
    laptop.set(reminder_repeat=None)
    rings(app, phone.note_id, FIRST)
    clock("2030-01-01T09:04:00Z")
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == ("2030-01-08T09:00:00Z", WEEKLY, False)
    clock("2030-01-01T09:04:30Z")
    phone.set(reminder_at=FIRST, reminder_repeat=DAILY)
    way(phone)
    assert phone.base["reminder_at"] == SECOND
    phone.set(reminder_repeat=None, reminder_at=FIRST)
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == (FIRST, None, True)


def test_the_same_repeating_reminder_sent_again_after_it_rang(app, two, way, clock):
    """The answer got lost, and the device tries again."""
    clock("2030-01-01T08:00:00Z")
    phone, _ = two()
    phone.set(reminder_at=FIRST, reminder_repeat=DAILY)
    before = phone.base, phone.now
    way(phone)
    phone.base, phone.now = before
    rings(app, phone.note_id, FIRST)
    clock("2030-01-01T09:02:00Z")
    n = way(phone)
    assert (n["reminder_at"], n["reminder_sent"]) == (SECOND, False)


def test_a_snooze_moves_one_time_and_keeps_the_rule(app, two, way, clock):
    clock("2030-01-01T09:01:00Z")
    phone, laptop = two(reminder_at=SECOND, reminder_repeat=DAILY)
    phone.set(reminder_at="2030-01-01T10:01:00Z")
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"]) == ("2030-01-01T10:01:00Z", DAILY)
    clock("2030-01-01T09:00:30Z")
    laptop.set(reminder_repeat=WEEKLY)  # earlier, on a device that hasn't heard of the snooze
    clock("2030-01-01T09:30:00Z")
    n = way(laptop)
    assert (n["reminder_at"], n["reminder_repeat"]) == ("2030-01-01T10:01:00Z", DAILY)


def test_a_snooze_that_arrives_late_still_rings_once(app, two, way, clock):
    """The phone was offline, and asleep when it should have rung."""
    clock("2030-01-01T09:01:00Z")
    phone, laptop = two(reminder_at=SECOND, reminder_repeat=DAILY)
    phone.set(reminder_at="2030-01-01T09:11:00Z")
    laptop.set(reminder_at="2030-01-01T09:21:00Z")
    before = phone.base, phone.now
    clock("2030-01-01T09:40:00Z")
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == ("2030-01-01T09:11:00Z", DAILY, False)
    rings(app, phone.note_id, "2030-01-01T09:40:20Z")
    phone.base, phone.now = before  # the answer got lost
    clock("2030-01-01T09:41:00Z")
    assert way(phone)["reminder_at"] == SECOND
    rings(app, laptop.note_id, "2030-01-02T09:00:10Z")
    clock("2030-01-02T09:30:00Z")  # it rang again since then, so that is over
    assert way(laptop)["reminder_at"] == "2030-01-03T09:00:00Z"


def test_a_new_rule_that_arrives_late_still_rings_for_its_first_time(two, way, clock):
    clock("2030-01-01T09:01:00Z")
    phone, _ = two(reminder_at=SECOND, reminder_repeat=DAILY)
    rule = WEEKLY.replace("T09", "T10")
    phone.set(reminder_at="2030-01-01T10:00:00Z", reminder_repeat=rule)
    clock("2030-01-01T10:20:00Z")
    n = way(phone)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == ("2030-01-01T10:00:00Z", rule, False)


def test_a_repeating_reminder_from_the_past_goes_on_to_its_next_time(client, user_h, clock):
    clock("2030-06-05T12:00:00Z")
    nid = make(client, user_h, reminder_at=FIRST, reminder_repeat=DAILY)
    n = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    assert (n["reminder_at"], n["reminder_sent"]) == ("2030-06-06T09:00:00Z", False)
    n = client.patch(f"/api/notes/{nid}/mine", json={"reminder_at": None}, headers=user_h).get_json()
    assert (n["reminder_at"], n["reminder_repeat"]) == (None, None)
    n = client.patch(f"/api/notes/{nid}/mine", json={"reminder_repeat": WEEKLY}, headers=user_h).get_json()
    assert (n["reminder_at"], n["reminder_repeat"]) == ("2030-06-11T09:00:00Z", WEEKLY)
    assert client.patch(f"/api/notes/{nid}/mine", json={"reminder_repeat": "FREQ=HOURLY"}, headers=user_h).status_code == 400


def test_undo_of_a_snooze_does_not_ring_again(app, client, user_h, two, way, clock):
    clock("2030-01-01T09:00:30Z")
    phone, laptop = two(reminder_at=FIRST, updated_at="2030-01-01T08:00:00Z")
    with app.app_context():
        db.session.get(Note, phone.note_id).reminder_sent_at = parse_dt("2030-01-01T09:00:20Z")
        db.session.commit()
    phone.set(reminder_at="2030-01-01T10:00:30Z")
    assert way(phone)["reminder_sent"] is False
    phone.set(reminder_at=FIRST)
    n = way(phone)
    assert (n["reminder_at"], n["reminder_sent"]) == (FIRST, True)
    # One that repeats goes on, also when the phone snoozed it before the server knew that it rang.
    laptop.pull()
    laptop.set(reminder_at="2030-01-01T10:00:30Z", reminder_repeat=DAILY)
    way(laptop)
    laptop.set(reminder_at=FIRST)
    n = way(laptop)
    assert (n["reminder_at"], n["reminder_repeat"], n["reminder_sent"]) == (SECOND, DAILY, False)


@pytest.mark.parametrize("slow", [0, 90, 900])
def test_done_and_undo_on_a_slow_clock_does_not_ring_again(app, client, user_h, clock, slow):
    """For someone it is shared with, whose clock is behind: it says that this was before the reminder rang."""
    bob = _reg(client, "bob")
    nid = make(client, user_h)
    share(client, user_h, nid, "bob", "view")
    clock("2030-01-01T08:59:00Z")
    phone = Device(client, bob, nid)
    phone.set(reminder_at=FIRST).settle()
    with app.app_context():
        NoteCollaborator.query.one().reminder_sent_at = parse_dt("2030-01-01T09:00:20Z")
        db.session.commit()
    clock("2030-01-01T09:01:00Z")
    phone.clock = -slow
    phone.pull()
    phone.set(reminder_at=None).settle()
    n = phone.set(reminder_at=FIRST).settle()
    assert (n["reminder_at"], n["reminder_sent"]) == (FIRST, True)


def old_app(device, changed_at, **changed):
    """A change of the reminder from a web app that knows no rules yet."""
    d = post(device.c, device.h, [{"id": device.note_id, **changed, "settings_at": changed_at,
                                   "base_settings": {"reminder_at": device.base["reminder_at"]}}])
    return d["notes"][0]["reminder_at"], d["notes"][0]["reminder_repeat"]


def test_a_web_app_that_knows_no_rules(app, two, clock):
    clock("2030-01-01T08:00:00Z")
    phone, laptop = two(reminder_at=FIRST, reminder_repeat=DAILY)
    later = "2030-01-01T18:00:00Z"
    assert old_app(phone, at(), reminder_at=later) == (later, DAILY)  # moves the next time
    phone.pull()
    assert old_app(phone, at(1), reminder_at=FIRST) == (FIRST, DAILY)
    phone.pull()
    rings(app, phone.note_id, FIRST)
    clock("2030-01-01T09:05:00Z")
    # "Done" for the time that rang is not the end of all of them. Taken away before it rang, it is gone.
    assert old_app(phone, at(), reminder_at=None) == (SECOND, DAILY)
    assert old_app(phone, "2030-01-01T08:30:00Z", reminder_at=None) == (None, None)
    laptop.pull()
    laptop.set(reminder_at=SECOND, reminder_repeat=DAILY).settle()
    assert old_app(laptop, at(), reminder_at=None) == (None, None)


def test_a_web_app_that_knows_no_rules_had_another_reminder(app, two, way, clock):
    """It took that one away offline. The one that repeats was set later on another device, and has rung since."""
    clock("2030-01-01T08:00:00Z")
    phone, laptop = two(reminder_at="2030-01-01T08:30:00Z")
    clock("2030-01-01T08:20:00Z")
    laptop.set(reminder_at=FIRST, reminder_repeat=DAILY)
    way(laptop)
    rings(app, laptop.note_id, FIRST)
    clock("2030-01-01T09:05:00Z")
    assert old_app(phone, "2030-01-01T08:10:00Z", reminder_at=None) == (SECOND, DAILY)


def test_a_change_from_before_the_web_app_knew_rules(two, way):
    """It was made offline, and the app was updated before it could be sent: then its base names no rule."""
    phone, laptop = two(reminder_at=FIRST)
    phone.write(content="typed offline").set(pinned=True)
    laptop.set(reminder_repeat=DAILY)
    way(laptop)
    base = {k: v for k, v in phone.body()["base_settings"].items() if k != "reminder_repeat"}
    n = phone.put(base_settings=base)
    assert (n["content"], n["pinned"], n["reminder_at"], n["reminder_repeat"]) == ("typed offline", True, FIRST, DAILY)


def test_a_new_note_made_offline_with_a_repeating_reminder(client, user_h, clock):
    """It arrives after the first time, and was typed in since: that time still rings, and the next ones do."""
    clock("2030-01-01T09:40:00Z")
    fields = {"reminder_at": FIRST, "reminder_repeat": DAILY, "updated_at": "2030-01-01T09:30:00Z"}
    nid = make(client, user_h, **fields, settings_at="2030-01-01T08:50:00Z")
    n = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    assert (n["reminder_at"], n["reminder_sent"]) == (FIRST, False)
    nid = make(client, user_h, **fields)  # put in at half past nine, say by an import
    n = client.get(f"/api/notes/{nid}", headers=user_h).get_json()
    assert (n["reminder_at"], n["reminder_sent"]) == (SECOND, False)


def test_a_rule_that_cannot_be_read_any_more_stops_nothing(app, two, way):
    phone, laptop = two(reminder_at=FIRST, reminder_repeat=DAILY)
    broken = DAILY.replace("TZID=UTC", "TZID=Mars/Base")
    with app.app_context():
        db.session.get(Note, phone.note_id).reminder_repeat = broken
        db.session.commit()
    phone.set(pinned=True)
    n = way(phone)
    assert (n["pinned"], n["reminder_at"], n["reminder_repeat"]) == (True, FIRST, broken)
    laptop.set(reminder_at=SECOND, reminder_repeat=WEEKLY)
    n = way(laptop)
    assert (n["reminder_at"], n["reminder_repeat"]) == (SECOND, WEEKLY)


def test_reminders_very_far_away(client, user_h):
    """Years ahead, and back again: none of it is too much for the calendar."""
    nid = make(client, user_h)
    far = "FREQ=YEARLY;INTERVAL=99;DTSTART=21990228T235900;TZID=Pacific/Kiritimati"
    for when in ("9000-12-31T23:59:59Z", "1900-01-01T00:00:00Z", "2199-02-28T09:59:00Z"):
        r = client.patch(f"/api/notes/{nid}/mine", json={"reminder_at": when, "reminder_repeat": far}, headers=user_h)
        n = r.get_json()
        assert r.status_code == 200 and n["reminder_at"] == ("2199-02-28T09:59:00Z" if when[0] < "9" else when), when
