"""Saving a note's text: which text a save started from, answers that got lost, and saves in the same moment."""
import hashlib
import threading
import uuid
from datetime import timedelta

from app.models import iso, utcnow

from .test_live import Ed, _reg


def make(client, h, content="", title="T"):
    r = client.post("/api/notes", json={"title": title, "content": content}, headers=h)
    return r.get_json()["id"]


def at(seconds):
    return iso(utcnow() + timedelta(seconds=seconds))


def text(client, h, nid):
    return client.get(f"/api/notes/{nid}", headers=h).get_json()["content"]


def test_a_save_whose_answer_got_lost_is_not_merged_with_itself(client, user_h):
    nid = make(client, user_h, "Milk\nBread")
    put = lambda **k: client.put(f"/api/notes/{nid}", json={"base_title": "T", "base_content": "Milk\nBread", **k}, headers=user_h).get_json()
    put(content="Milk and tea\nBread")  # the server has it, the device never hears so
    lost = hashlib.sha256("Milk and tea\nBread".encode()).hexdigest()
    # Typed on: without the hash the first save looks like someone else's edit of the same words.
    assert put(content="Milk or coffee\nBread", sent_hashes=["0" * 64, lost])["content"] == "Milk or coffee\nBread"
    # Someone else's text is still merged, whatever was sent before.
    client.put(f"/api/notes/{nid}", json={"content": "Milk or coffee\nBread\nEggs"}, headers=user_h)
    assert put(content="Milk or coffee!\nBread", base_content="Milk or coffee\nBread", sent_hashes=[lost])["content"] == "Milk or coffee!\nBread\nEggs"
    # And nonsense in the field changes nothing.
    assert put(content="Milk or coffee!\nBread\nEggs", base_content="Milk or coffee!\nBread\nEggs", sent_hashes="x").get("content") == "Milk or coffee!\nBread\nEggs"


def test_a_lost_answer_counts_too_when_the_note_was_pinned_elsewhere_since(client, user_h):
    nid = make(client, user_h, "Milk\nBread")
    put = lambda **k: client.put(f"/api/notes/{nid}", json={"base_title": "T", "base_content": "Milk\nBread", **k}, headers=user_h).get_json()
    before = put(content="Milk and tea\nBread")["updated_at"]  # the device never hears back, and types on
    client.patch(f"/api/notes/{nid}", json={"pinned": True}, headers=user_h)  # makes the note newer than that edit
    lost = hashlib.sha256("Milk and tea\nBread".encode()).hexdigest()
    saved = put(content="Milk or coffee\nBread", updated_at=before, sent_hashes=[lost])
    assert saved["content"] == "Milk or coffee\nBread" and saved["pinned"]


def at_once(app, jobs):
    """Run the jobs in threads of their own, each with its own client, all starting together."""
    gate, errors = threading.Barrier(len(jobs)), []

    def run(job):
        c = app.test_client()
        gate.wait()
        r = job(c)
        if r.status_code >= 400:
            errors.append(r.get_json())
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors


def test_two_devices_saving_in_the_same_moment_keep_both_edits(app, client, user_h):
    base = "\n".join(f"line {i}" for i in range(400))
    for _ in range(12):
        nid = make(client, user_h, base)

        def save(new):
            return lambda c: c.put(f"/api/notes/{nid}", json={"content": base.replace(*new), "base_content": base, "base_title": "T"}, headers=user_h)
        at_once(app, [save(("line 1\n", "phone\n")), save(("line 398\n", "laptop\n"))])
        assert "phone" in text(client, user_h, nid) and "laptop" in text(client, user_h, nid)


def test_two_first_saves_of_one_note_in_the_same_moment(app, client, user_h):
    nid = str(uuid.uuid4())
    put = lambda c: c.put(f"/api/notes/{nid}", json={"title": "T", "content": "hello"}, headers=user_h)
    at_once(app, [put, put, put])
    assert text(client, user_h, nid) == "hello"


def test_a_save_and_live_typing_in_the_same_moment_keep_both_edits(app, client, user_h):
    bob = _reg(client, "bob")
    base = "\n".join(f"line {i}" for i in range(200))
    for _ in range(10):
        nid = make(client, user_h, base)
        client.post(f"/api/notes/{nid}/collaborators", json={"username": "bob", "permission": "edit"}, headers=user_h)
        ed = Ed(client, bob, nid)
        ed.poll()
        ed.type(0, "typed ")
        live = {"client": ed.id, "since": ed.since, "session": ed.session, "updates": ed.pending}
        at_once(app, [
            lambda c: c.post(f"/api/notes/{nid}/live", json=live, headers=bob),
            lambda c: c.put(f"/api/notes/{nid}", json={"content": base + "\nsaved", "base_content": base, "base_title": "T"}, headers=user_h)])
        ed.poll()  # folds in whatever came last
        now = text(client, user_h, nid)
        assert now.startswith("typed ") and now.endswith("saved"), now[:20] + now[-20:]


def test_the_same_save_again_counts_once(client, user_h):
    """The answer got lost, and someone else's change went in between: merging it again would double the words."""
    nid = make(client, user_h, "- milk\n- eggs")
    put = lambda **k: client.put(f"/api/notes/{nid}", json={"base_title": "T", "base_content": "- milk\n- eggs", **k}, headers=user_h).get_json()["content"]
    put(content="- milk (2)\n- eggs")
    mine = {"content": "- milk\n- eggs\n- dates", "updated_at": at(5)}
    both = "- milk (2)\n- eggs\n- dates"
    assert put(**mine) == both
    assert put(**mine) == both
    assert put(**mine, sent_hashes=[hashlib.sha256(mine["content"].encode()).hexdigest()]) == both


def test_a_new_notes_first_save_again_keeps_what_was_added_since(client, user_h):
    nid = str(uuid.uuid4())
    put = lambda **k: client.put(f"/api/notes/{nid}", json={"title": "", "base_title": "", **k}, headers=user_h).get_json()["content"]
    first = {"content": "Packing\nPassport", "base_content": "", "updated_at": at(-60)}
    put(**first)
    put(content="Packing list\nPassport\nTickets", base_content="Packing\nPassport", updated_at=at(-30))
    assert put(**first) == "Packing list\nPassport\nTickets"


def test_the_same_edit_made_again_later_counts(client, user_h):
    """Ticked, unticked and ticked again: the same words, but a new edit."""
    a, b = "- [ ] a\n- [ ] b", "- [x] a\n- [ ] b"
    nid = make(client, user_h, a)
    put = lambda s, base, content: client.put(f"/api/notes/{nid}", json={"content": content, "base_title": "T", "base_content": base, "updated_at": at(s)}, headers=user_h).get_json()["content"]
    put(1, a, b)
    put(2, b, a)
    put(3, a, a + "\n- [ ] c")
    assert put(4, a, b) == b + "\n- [ ] c"
