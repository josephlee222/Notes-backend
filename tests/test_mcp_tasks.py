"""Phase 2 cards: list_tasks and the tasks card, the agenda card, and their card actions."""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from app import tasks as tk
from app.models import iso, utcnow

from .test_mcp import new_note, pat
from .test_mcp_cards import cards, initialize, raw_call, tools, wait_capable  # noqa: F401 (fixture)

TRIP = ("# Trip\n- [ ] Book flights 📅 2026-12-09\n- [ ] Pack\n  - [ ] Charger due:2026-12-11\n- [x] Visa 📅 2026-12-01\n"
        "```\n- [ ] in code 📅 2026-12-11\n```\nParagraph\n- [ ] Call Ana 📅 2026-12-30")


def test_parser_matches_the_web_app():
    items = tk.tasks_in(TRIP)
    assert [(t["line"], t["text"], t["due"], t["done"]) for t in items] == [
        (1, "Book flights", "2026-12-09", False), (2, "Pack", None, False), (3, "Charger", "2026-12-11", False),
        (4, "Visa", "2026-12-01", True), (9, "Call Ana", "2026-12-30", False)]
    assert items[2]["parent_text"] == "Pack" and items[4]["parent_text"] is None  # a paragraph ends the list
    today = "2026-12-11"
    assert [tk.group(d, today) for d in (None, "2026-12-09", today, "2026-12-12", "2026-12-18", "2026-12-19")] == \
        ["none", "overdue", "today", "tomorrow", "week", "later"]
    assert tk.counts(TRIP) == {"done": 1, "total": 5}


@pytest.mark.parametrize("content, found", json.loads((Path(__file__).parent / "task_cases.json").read_text("utf-8")))
def test_tasks_are_those_of_the_web_app(content, found):
    # (The same cases as the web app's: Notes-frontend src/tasks.cases.json.)
    assert [[t["line"], t["done"], t["text"], t["due"], t["parent_text"]] for t in tk.tasks_in(content)] == found


def test_a_date_is_changed_where_it_stands():
    def to(line, due):
        return tk.set_due(line, 0, line, due)[2]
    assert to("- [ ] pay due:2026-01-02 for **it**", "2026-02-02") == "- [ ] pay 📅 2026-02-02 for **it**"
    # (The first date is the one that counts: the other one doesn't take its place.)
    assert to("- [ ] a 📅 2026-01-02 or 📅 2026-01-05", "2026-02-02") == "- [ ] a 📅 2026-02-02 or 📅 2026-01-05"
    assert to("- [ ] pay **📅 2026-01-02**", None) == "- [ ] pay"


def test_changing_one_item():
    new, line, raw, _ = tk.set_due(TRIP, 2, "- [ ] Pack", "2026-12-20")
    assert raw == "- [ ] Pack 📅 2026-12-20" and line == 2
    new, _, raw, _ = tk.set_due(new, 1, "- [ ] Book flights 📅 2026-12-09", None)
    assert raw == "- [ ] Book flights"
    assert tk.set_due(TRIP, 1, "- [ ] Gone", None) is None  # stale card: nothing changes
    moved = "intro\n" + TRIP
    new, line, raw, _ = tk.toggle(moved, 2, "- [ ] Book flights 📅 2026-12-09", True)
    assert line == 2 and raw.startswith("- [x]")
    body, at = tk.append_item("- [ ] a\n\n", "  b   c ", "2026-12-24")
    assert body == "- [ ] a\n- [ ] b c 📅 2026-12-24\n" and at == 1
    assert tk.valid_day("2026-02-29") is False and tk.valid_day("2028-02-29")


def test_list_tasks(app, client, admin_h, cards):  # noqa: F811
    n = new_note(client, admin_h, title="Trip", content=TRIP)
    new_note(client, admin_h, title="Secret", content="- [ ] hidden 📅 2026-12-11", locked=True)
    token = pat(client, admin_h)

    # Text for everyone: grouped like the Tasks page, from the user's own "today".
    text = raw_call(cards, token, "list_tasks", today="2026-12-11")["content"][0]["text"]
    assert text.index("Overdue") < text.index("Book flights") < text.index("Today") < text.index("Charger")
    assert "hidden" not in text and "in code" not in text and "Visa" not in text
    assert f"note `{n['id']}`, line 3" in text

    initialize(cards, token)
    wait_capable(app)
    res = raw_call(cards, token, "list_tasks", status="all", today="2026-12-11")
    card = res["structuredContent"]
    assert card["card"] == "tasks" and card["total"] == 5 and card["today"] == "2026-12-11"
    assert card["notes"][n["id"]]["title"] == "Trip" and card["notes"][n["id"]]["can_edit"] is True
    assert card["items"][-1]["text"] == "Visa"  # done items last
    assert raw_call(cards, token, "list_tasks", query="ana")["structuredContent"]["total"] == 1
    assert raw_call(cards, token, "list_tasks", due_before="2026-12-10")["structuredContent"]["total"] == 1
    assert raw_call(cards, token, "list_tasks", today="11/12")["isError"]

    # Card actions: date an item, then quick add (makes the Tasks note the first time).
    res = raw_call(cards, token, "ui_set_task_due", note_id=n["id"], line=2, text="- [ ] Pack", due="2026-12-20")
    assert res["structuredContent"]["items"][0]["due"] == "2026-12-20"
    assert "Pack 📅 2026-12-20" in client.get(f"/api/notes/{n['id']}", headers=admin_h).get_json()["content"]
    res = raw_call(cards, token, "ui_add_task", text="Buy adapter", due="2026-12-15")
    first = res["structuredContent"]
    assert first["items"][0]["text"] == "Buy adapter" and first["items"][0]["line"] == 0
    res = raw_call(cards, token, "ui_add_task", text="Print tickets")
    again = res["structuredContent"]
    assert again["items"][0]["note_id"] == first["items"][0]["note_id"] and again["items"][0]["line"] == 1

    # The web app names the note in the person's language: quick add goes there too, not to a new one.
    client.patch(f"/api/notes/{first['items'][0]['note_id']}", json={"title": " 任務 "}, headers=admin_h)
    res = raw_call(cards, token, "ui_add_task", text="Pack")
    assert res["structuredContent"]["items"][0]["note_id"] == first["items"][0]["note_id"]
    # A note named "Tasks" comes before it, even one edited longer ago.
    tasks = client.post("/api/notes", json={"title": "Tasks", "content": ""}, headers=admin_h).get_json()
    client.patch(f"/api/notes/{first['items'][0]['note_id']}", json={"color": "teal"}, headers=admin_h)
    res = raw_call(cards, token, "ui_add_task", text="Pay")
    assert res["structuredContent"]["items"][0]["note_id"] == (tasks.get("note") or tasks)["id"]

    ro = pat(client, admin_h, scopes=("notes:read",))
    initialize(cards, ro)
    wait_capable(app)
    assert raw_call(cards, ro, "ui_add_task", text="nope")["isError"]


def test_agenda_card(app, client, admin_h, cards):  # noqa: F811
    n = new_note(client, admin_h, title="Dentist", content="Bring forms\n- [ ] Pay bill 📅 2026-12-12")
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    res = raw_call(cards, token, "set_reminder", note_id=n["id"], reminder_at="2026-12-12T09:30:00+08:00")
    card = res["structuredContent"]
    assert card["card"] == "agenda" and card["focus"] == n["id"] and card["change"]["kind"] == "reminder"
    assert card["reminders"] == [{"note_id": n["id"], "at": "2026-12-12T01:30:00Z"}]
    assert [t["text"] for t in card["tasks"]] == ["Pay bill"]

    res = raw_call(cards, token, "agenda", start="2026-12-07T00:00:00Z", end="2026-12-14T00:00:00Z")
    assert "Tasks due:" in res["content"][0]["text"] and res["structuredContent"]["card"] == "agenda"
    week = raw_call(cards, token, "ui_agenda", start="2026-12-14T00:00:00Z", end="2026-12-21T00:00:00Z")
    assert week["structuredContent"]["reminders"] == []
    assert raw_call(cards, token, "ui_agenda", start="2026-01-01T00:00:00Z", end="2026-12-01T00:00:00Z")["isError"]

    res = raw_call(cards, token, "ui_set_reminder", note_id=n["id"], reminder_at=None)
    assert res["structuredContent"] == {"v": 1, "card": "reminder", "note_id": n["id"], "at": None}
    assert client.get(f"/api/notes/{n['id']}", headers=admin_h).get_json()["reminder_at"] is None


def test_cards_with_a_reminder_that_repeats(app, client, admin_h, cards):  # noqa: F811
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    now = utcnow().replace(second=0, microsecond=0)

    def day(n):
        return iso(now + timedelta(days=n, hours=1))
    start = (now + timedelta(hours=1)).strftime("%Y%m%dT%H%M00")
    rule = f"FREQ=DAILY;INTERVAL=2;DTSTART={start};TZID=UTC"
    n = new_note(client, admin_h, title="Pill", content="x", reminder_at=day(0), reminder_repeat=rule)
    card = raw_call(cards, token, "agenda", start=day(-1), end=day(5))["structuredContent"]
    row = {"note_id": n["id"]}
    assert card["reminders"] == [{**row, "at": day(0)}, {**row, "at": day(2), "later": True}, {**row, "at": day(4), "later": True}]
    assert (card["notes"][n["id"]]["repeats"], card["notes"][n["id"]]["rule"]) == ("every 2 days", rule)
    assert raw_call(cards, token, "get_note", note_id=n["id"])["structuredContent"]["note"]["repeats"] == "every 2 days"

    def move(**to):
        got = raw_call(cards, token, "ui_set_reminder", note_id=n["id"], **to)["structuredContent"]
        d = client.get(f"/api/notes/{n['id']}", headers=admin_h).get_json()
        assert got["at"] == d["reminder_at"]
        return got.get("later", [])[:2], d["reminder_repeat"]
    # A snooze keeps the rule. Clearing ends it, and Undo brings it back.
    assert move(reminder_at=day(1)) == ([day(2), day(4)], rule)
    assert move(reminder_at=None) == ([], None)
    assert move(reminder_at=day(1), reminder_repeat=rule) == ([day(2), day(4)], rule)


def test_agenda_card_has_what_is_overdue(app, client, admin_h, cards):  # noqa: F811
    now = utcnow()

    def day(n):
        return (now + timedelta(days=n)).date().isoformat()
    new_note(client, admin_h, title="Bills", content=f"- [ ] rent 📅 {day(-9)}\n- [ ] gym 📅 {day(0)}\n- [x] tax 📅 {day(-9)}")
    for title, days in (("Dentist", -3), ("Long ago", -40), ("Soon", 1)):
        new_note(client, admin_h, title=title, content="", reminder_at=iso(now + timedelta(days=days)))
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)

    def card(tool, first, last):
        c = raw_call(cards, token, tool, start=f"{day(first)}T00:00:00Z", end=f"{day(last)}T00:00:00Z")["structuredContent"]
        return [c["notes"][r["note_id"]]["title"] for r in c["reminders"]], [t["text"] for t in c["tasks"]], c["more_late"]
    for tool in ("agenda", "ui_agenda"):  # (the second when the person comes back from another week)
        assert card(tool, 0, 7) == (["Dentist", "Soon"], ["rent", "gym"], 0)
        assert card(tool, 5, 12) == ([], [], 0)  # without today, nothing is
    # A long list has the oldest, as in the text, and says how many it left out. Yesterday is there for the week strip.
    new_note(client, admin_h, title="Old", content="\n".join(f"- [ ] old {i} 📅 {day(-8)}" for i in range(40))
             + f"\n- [ ] yesterday 📅 {day(-1)}")
    _, tasks, more = card("agenda", 0, 7)
    assert tasks == ["rent", *(f"old {i}" for i in range(29)), "yesterday", "gym"] and more == 11


def test_new_tools_are_listed(app, client, admin_h, user_h, cards):  # noqa: F811
    token = pat(client, admin_h)
    initialize(cards, token)
    wait_capable(app)
    listed = tools(cards, token)
    for name in ("list_tasks", "agenda", "list_reminders", "set_reminder"):
        assert listed[name]["_meta"]["ui"]["resourceUri"].startswith("ui://notes/app-")
    for name in ("ui_set_task_due", "ui_add_task", "ui_agenda", "ui_set_reminder"):
        assert listed[name]["_meta"]["ui"]["visibility"] == ["app"]
    # Everyone gets list_tasks as a plain tool, even without cards.
    plain = tools(cards, pat(client, user_h))
    assert "list_tasks" in plain and "ui_add_task" not in plain
