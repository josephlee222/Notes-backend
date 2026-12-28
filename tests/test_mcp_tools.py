"""What the tools answer to an AI app: nothing left out without saying so, nothing done by half or by mistake."""
import base64
import io
import json
import re
import time
import zoneinfo
from datetime import datetime, timedelta

import pytest
from PIL import Image as PILImage

from app import tasks as tk
from app.extensions import db
from app.models import McpAudit, Note, NoteVersion, User, utcnow

from .test_mcp import _make_user, call, mcp_client, new_note, pat, rpc  # noqa: F401
from .test_mcp_v2 import confirm

ALL = ("notes:read", "notes:write", "notes:trash", "notes:share")
NOW = datetime(2026, 12, 26, 23, 30)  # 27 December, 7:30 in Singapore


@pytest.fixture
def token(client, user_h):
    return pat(client, user_h, scopes=ALL)


@pytest.fixture
def ask(mcp_client, token):  # noqa: F811
    """ask(tool, ...) -> its text; ask.wrong(tool, ...) -> the text of the error it must answer with."""
    def ask(name, **args):
        text, err = call(mcp_client, token, name, **args)
        assert not err, text
        return text

    def wrong(name, **args):
        text, err = call(mcp_client, token, name, **args)
        assert err, text
        return text
    ask.wrong = wrong
    return ask


def content(client, h, n):
    return client.get(f"/api/notes/{n['id']}", headers=h).get_json()["content"]


def block(text, title):
    """The lines under one of the agenda's headings ("" without it)."""
    return next((b for b in text.split("\n\n") if b.startswith(title + ":")), "")


# ---- arguments -------------------------------------------------------------------

def test_unknown_arguments_are_refused(app, ask, client, user_h, mcp_client, token):  # noqa: F811
    text = ask.wrong("create_note", title="tagged", body="BODY", tags=["a"])
    assert '"body", "tags"' in text and "title (required), content, labels" in text
    assert 'no argument "q"' in ask.wrong("search_notes", q="x")
    # Nothing can get lost where there are none, and some apps make one up for such a tool.
    assert ask("list_labels", random_string="dummy") == "No labels yet."
    with app.app_context():
        assert Note.query.count() == 0
    # What apps add for themselves gets through: _meta beside the arguments, and names with a "_" among them.
    r = rpc(mcp_client, token, "tools/call", {"name": "create_note", "_meta": {"progressToken": 1, "app/x": "y"},
                                              "arguments": {"title": "ok", "content": "x", "_meta": {"a": 1}}})
    assert "Created" in r.json()["result"]["content"][0]["text"]
    tools = rpc(mcp_client, token, "tools/list").json()["result"]["tools"]
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)
    # A tool's own "title" argument is still described; pydantic's titles ("Note Id") are not sent.
    create = next(t for t in tools if t["name"] == "create_note")["inputSchema"]
    assert create["properties"]["title"]["maxLength"] == 255 and "title" not in create["properties"]["content"]


NO_NOTE = "00000000-0000-0000-0000-000000000000"
BAD = {  # tool: arguments a client might get wrong, each answered with words an AI app can act on
    "search_notes": [{"limit": 500}, {"cursor": 10 ** 30}, {"updated_after": "yesterday"}, {"archived": "yes"}],
    "list_notes": [{"cursor": -1}, {"archived": True}],
    "get_note": [{}, {"note_id": NO_NOTE}, {"note_id": "Shopping list"}, {"note_id": 7}, {"offset": -5, "note_id": NO_NOTE}],
    "get_notes": [{"note_ids": []}, {"note_ids": "x"}, {"note_ids": [NO_NOTE] * 1 + [f"{i}" for i in range(30)]}],
    "find_note": [{"title": ""}, {"title": "  "}],
    "get_backlinks": [{"note_id": "x"}],
    "note_links": [{"note_id": NO_NOTE}],
    "graph_overview": [{"include_archived": "maybe"}],
    "agenda": [{"start": "tomorrow"}, {"today": "27/12/2026"}, {"time_zone": "Berlin"}, {"time_zone": "Europe"}, {"start": "2026-12-28", "end": "2026-12-01"},
               {"start": "2020-01-01", "end": "2026-01-01"}, {"end": "9999-12-31T00:00:00Z"}],
    "list_tasks": [{"status": "overdue"}, {"due_before": "next week"}, {"today": "2026-02-30"}, {"limit": 0}],
    "update_task": [{"note_id": NO_NOTE, "text": "a"}, {"note_id": NO_NOTE, "text": "a", "done": True},
                    {"note_id": NO_NOTE, "text": "a", "due": "tomorrow"}, {"note_id": NO_NOTE, "done": True}],
    "list_reminders": [{"start": "x"}, {"start": "2026-12-28T00:00:00Z", "end": "2026-12-01T00:00:00Z"}],
    "list_versions": [{"note_id": NO_NOTE}],
    "get_version": [{"note_id": NO_NOTE, "version_id": 1}, {"note_id": "$NOTE", "version_id": 99999},
                    {"note_id": "$NOTE", "version_id": 10 ** 30}],
    "list_comments": [{"note_id": NO_NOTE}],
    "list_templates": [{"limit": 1000}],
    "list_trash": [{"cursor": "first"}],
    "list_labels": [],  # (these two take no arguments)
    "list_notebooks": [],
    "browse_marketplace": [{"category": "fun"}, {"sort": "best"}],
    "get_marketplace_template": [{"template_id": "nope"}, {"template_id": NO_NOTE}],
    "create_note": [{"content": "no title"}, {"title": "x" * 256}, {"title": "x", "color": "hotpink"},
                    {"title": "x", "reminder_at": "2026-12-27T09:00:00"}, {"title": "x", "template_id": "Meeting"},
                    {"title": "x", "labels": "work"}],
    "append_to_note": [{"note_id": "$NOTE", "text": " \n"}, {"note_id": "$NOTE", "text": "x", "under_heading": "Nope"},
                       {"note_id": "$NOTE"}, {"note_id": NO_NOTE, "text": "x"}],
    "replace_in_note": [{"note_id": "$NOTE", "find": "nowhere", "replace": ""}, {"note_id": "$NOTE", "find": "", "replace": ""}],
    "update_note": [{"note_id": "$NOTE", "content": "x"}, {"note_id": "$NOTE", "content": "x", "expected_updated_at": "now"}],
    "set_note_properties": [{"note_ids": ["$NOTE"]}, {"note_ids": ["$NOTE"], "color": "#ff0000"},
                            {"note_ids": ["$NOTE", NO_NOTE], "pinned": True}],
    "set_reminder": [{"note_id": "$NOTE"}, {"note_id": "$NOTE", "reminder_at": "2026-12-27"},
                     {"note_id": "$NOTE", "reminder_at": "at nine"},
                     *({"note_id": "$NOTE", "reminder_at": "2027-01-04T09:00:00+08:00", "time_zone": "Asia/Singapore", **more}
                       for more in ({"repeat": "hourly"}, {"repeat": "FREQ=DAILY;COUNT=3"}, {"repeat": "FREQ=MONTHLY;BYDAY=1MO"},
                                    {"repeat": "daily", "time_zone": None}, {"repeat": "daily", "time_zone": "Singapore time"},
                                    {"repeat": "daily", "reminder_at": None}))],
    "rename_label": [{"old": "nope", "new": "x"}, {"old": "a"}],
    "add_comment": [{"note_id": "$NOTE", "body": ""}, {"note_id": "$NOTE", "body": "x", "quote": "not there"}],
    "resolve_comment": [{"note_id": "$NOTE", "comment_id": 999}, {"note_id": "$NOTE", "comment_id": 10 ** 30}],
    "delete_comment": [{"note_id": "$NOTE", "comment_id": 999}],
    "restore_version": [{"note_id": "$NOTE", "version_id": 999}],
    "restore_from_trash": [{"note_id": NO_NOTE}],
    "upload_image": [{"data_base64": ""}, {"data_base64": "https://example.com/a.png"}, {"data_base64": "data:image/png;base64,AAAA"}],
    "trash_note": [{"note_ids": [NO_NOTE]}, {"note_ids": ["$NOTE"], "confirm_token": "yes"}],
    "share_note": [{"note_id": "$NOTE"}, {"note_id": "$NOTE", "username": "nobody-xyz"}, {"note_id": "$NOTE", "username": "alice"},
                   {"note_id": "$NOTE", "username": "bob", "permission": "owner"}],
    "unshare_note": [{"note_id": "$NOTE"}, {"note_id": "$NOTE", "username": "nobody-xyz"}, {"note_id": "$NOTE", "public_link": True}],
    "publish_notebook": [{"label": "nope"}, {"label": "a", "slug": "my book!"}, {"label": ""}],
    "update_notebook": [{"notebook_id": 99}, {"notebook_id": 10 ** 30, "title": "x"}],
    "unpublish_notebook": [{"notebook_id": 99}, {"notebook_id": "book"}],
    "install_template": [{"template_id": "nope"}],
    "publish_template": [{"note_id": "$EMPTY"}, {"note_id": "$NOTE", "category": "fun"}],
    "update_notes_matching": [{}, {"label": "a"}],
}


def test_every_tool_answers_a_wrong_call(app, ask, client, user_h, mcp_client, token):  # noqa: F811
    app.config["MCP_CALLS_PER_MINUTE"] = 1000
    note = new_note(client, user_h, title="Note", content="text", tags=["a"])
    empty = new_note(client, user_h, title="", content="")
    named = {"$NOTE": note["id"], "$EMPTY": empty["id"]}
    names = {t["name"] for t in rpc(mcp_client, token, "tools/list").json()["result"]["tools"]}
    assert names == set(BAD)  # a new tool belongs in the list above
    for tool, cases in BAD.items():
        for args in [{"nonsense": 1}, *cases] if cases else []:
            args = json.loads(re.sub(r"\$\w+", lambda m: named[m.group()], json.dumps(args)))
            text = ask.wrong(tool, **args)
            assert re.fullmatch(rf"(Error executing tool {tool}: |Nothing was done: ).+", text, re.S), (tool, args, text)
    with app.app_context():
        assert not McpAudit.query.filter_by(summary="internal error").count()
        n = db.session.get(Note, note["id"])
        assert (n.title, n.content, n.tags, n.pinned, n.reminder_at) == ("Note", "text", ["a"], False, None)
        assert Note.query.count() == 2


# ---- times -----------------------------------------------------------------------

def test_reminder_needs_a_time_zone(app, ask, client, user_h):
    n = new_note(client, user_h, title="Dentist", content="x")
    for bad in ("2026-12-27T09:00:00", "2026-12-27"):
        text = ask.wrong("set_reminder", note_id=n["id"], reminder_at=bad)
        assert "UTC offset" in text and "2026-12-27T0" in text and "+08:00 in Singapore" in text
    ask.wrong("create_note", title="x", reminder_at="2026-12-27T09:00:00")
    with app.app_context():
        assert Note.query.count() == 1 and Note.query.one().reminder_at is None
    # The answer has the time as it was given, so the app sees the hour it meant.
    assert "set for 2026-12-27T09:00:00+08:00." in ask("set_reminder", note_id=n["id"], reminder_at="2026-12-27T09:00:00+08:00")
    assert "Reminder at 2026-12-27T09:00:00Z." in ask("create_note", title="y", reminder_at="2026-12-27T09:00:00Z")
    with app.app_context():
        assert db.session.get(Note, n["id"]).reminder_at == datetime(2026, 12, 27, 1)
    assert "cleared" in ask("set_reminder", note_id=n["id"], reminder_at=None)


def test_a_reminder_that_repeats(app, ask, client, user_h, monkeypatch):
    for place in ("mcp_server.tools", "app.services.notes", "app.notes"):
        monkeypatch.setattr(f"{place}.utcnow", lambda: datetime(2026, 12, 30, 12))
    n = new_note(client, user_h, title="Pill", content="x")

    def set_to(at, **more):
        return ask("set_reminder", note_id=n["id"], reminder_at=at, **more)

    def held():
        d = client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()
        return d["reminder_at"], d["reminder_repeat"]

    assert "time_zone=" in ask.wrong("set_reminder", note_id=n["id"], reminder_at="2027-01-04T09:00:00+08:00", repeat="daily")
    here, rule = {"time_zone": "Asia/Singapore"}, "DTSTART=20270102T090000;TZID=Asia/Singapore"
    # 2 January 2027 is a Saturday: the first ring is on the Monday after it.
    assert set_to("2027-01-02T09:00:00+08:00", repeat="weekdays", **here) == (
        "Reminder set for 2027-01-04T09:00:00+08:00. It repeats every weekday at 09:00 (Asia/Singapore).")
    assert held() == ("2027-01-04T01:00:00Z", f"FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;{rule}")
    # The same moment written another way, on the user's clocks without an offset, and with seconds.
    for at in ("2027-01-02T01:00:00Z", "2027-01-02T09:00:00", "2027-01-02T09:00:40+08:00"):
        assert "set for 2027-01-02T09:00:00+08:00. It repeats every 2 weeks on Tuesday and Saturday at" in set_to(
            at, repeat="RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=TU,SA", **here)
        assert held() == ("2027-01-02T01:00:00Z", f"FREQ=WEEKLY;INTERVAL=2;BYDAY=TU,SA;{rule}")
    # A first time that has passed is where it counts from.
    assert "set for 2026-12-31T09:00:00+01:00. It repeats every month on day 31 (the last day in shorter months) at 09:00" in set_to(
        "2026-08-31T09:00:00+02:00", repeat="monthly", time_zone="Europe/Berlin")

    # Without repeat only the next time moves, and the answer says so.
    text = set_to("2027-01-05T18:00:00+08:00")
    assert "set for 2027-01-05T18:00:00+08:00. Only its next time moved: after that it goes on repeating every month" in text
    assert 'repeat="none"' in text and held()[1].startswith("FREQ=MONTHLY")
    assert "reminder: 2027-01-05T10:00:00Z, repeats every month on day 31 (the last day in shorter months) at 09:00 " \
           "(Europe/Berlin)" in ask("get_note", note_id=n["id"])
    assert set_to("2027-01-05T18:00:00+08:00", repeat="none") == "Reminder set for 2027-01-05T18:00:00+08:00."
    assert held()[1] is None
    assert set_to("2026-12-27T09:00:00+08:00").endswith("That time has passed, so it won't ring.")
    set_to("2027-01-02T09:00:00+08:00", repeat="daily", **here)
    assert set_to(None) == "Reminder cleared." and held() == (None, None)


def test_reminders_that_repeat_in_a_range_of_days(ask, client, user_h, monkeypatch):
    for place in ("mcp_server.tools", "app.notes"):
        monkeypatch.setattr(f"{place}.utcnow", lambda: datetime(2026, 12, 27, 2))  # 10:00 in Singapore
    for title, at, rule in (("Pill", "2026-12-28T01:00:00Z", "FREQ=DAILY;DTSTART=20261201T090000;TZID=Asia/Singapore"),
                            ("Bins", "2026-12-27T12:30:00Z", "FREQ=WEEKLY;BYDAY=MO,TH;DTSTART=20261201T190000;TZID=Asia/Singapore"),
                            ("Tax", "2027-04-01T01:00:00Z", "FREQ=YEARLY;DTSTART=20260401T090000;TZID=Asia/Singapore")):
        new_note(client, user_h, title=title, content="", reminder_at=at, reminder_repeat=rule)
    new_note(client, user_h, title="Once", content="", reminder_at="2027-01-05T01:00:00Z")
    here = {"time_zone": "Asia/Singapore"}
    # This week: Bins was snoozed to this evening, and rings on its own days after that.
    text = ask("agenda", today="2026-12-27", **here)
    assert [line.split(" · id ")[0] for line in block(text, "Reminders").splitlines()[1:]] == [
        "- 2026-12-27T20:30:00+08:00 · **Bins**", "- 2026-12-28T09:00:00+08:00 · **Pill**"]
    assert "repeats every week on Monday and Thursday at 19:00 (Asia/Singapore), in this range on 2026-12-27, 2026-12-28, " \
           "2026-12-31" in text and "Overdue" not in text
    # A week to come, before which they ring as well.
    text = ask("list_reminders", start="2027-01-04", end="2027-01-06", **here)
    assert "3 note(s)" in text and "Tax" not in text
    assert "reminder: 2026-12-28T09:00:00+08:00, repeats every day at 09:00 (Asia/Singapore), in this range on 2027-01-04, " \
           "2027-01-05, 2027-01-06" in text
    assert "Monday and Thursday at 19:00 (Asia/Singapore), in this range on 2027-01-04" in text
    # A long time says that there are more, and one that is over has none.
    text = ask("list_reminders", start="2026-12-27", end="2027-04-30", **here)
    assert "2027-01-05, 2027-01-06 and so on" in text and "every year on 1 April at 09:00 (Asia/Singapore), in this range on 2027-04-01" in text
    assert ask("list_reminders", start="2026-12-01", end="2026-12-20", **here) == "No reminders in that range."
    # Moved to an hour earlier it rings twice on one day, which is still one day.
    new_note(client, user_h, title="Early", content="", reminder_at="2027-05-05T00:00:00Z",
             reminder_repeat="FREQ=WEEKLY;BYDAY=WE;DTSTART=20270505T090000;TZID=Asia/Singapore")
    text = ask("list_reminders", start="2027-05-05", end="2027-05-12", **here)
    assert "Wednesday at 09:00 (Asia/Singapore), in this range on 2027-05-05, 2027-05-12\n" in text


@pytest.fixture
def december(client, user_h, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.utcnow", lambda: NOW)
    new_note(client, user_h, title="Todo", content="- [ ] rent 📅 2026-12-20\n- [ ] shop 📅 2026-12-27\n"
             "- [ ] cook 📅 2026-12-28\n- [ ] clean 📅 2026-12-30\n- [x] done 📅 2026-12-20")
    new_note(client, user_h, title="Missed", content="long text " * 50, reminder_at="2026-12-24T01:00:00Z")
    new_note(client, user_h, title="Early", content="", reminder_at="2026-12-26T23:00:00Z")  # 7:00 on the 27th
    new_note(client, user_h, title="Dentist", content="", reminder_at="2026-12-27T01:00:00Z")  # 9:00
    new_note(client, user_h, title="Long ago", content="", reminder_at="2026-10-01T01:00:00Z")
    new_note(client, user_h, title="Put away", content="- [ ] archived thing 📅 2026-12-21", archived=True,
             reminder_at="2026-12-27T02:00:00Z")


def test_agenda_starts_with_what_is_overdue(ask, december):
    text = ask("agenda", start="2026-12-27T00:00:00+08:00", end="2026-12-28T00:00:00+08:00")
    assert text.startswith("Agenda 2026-12-27 to 2026-12-27. Today is 2026-12-27. Times are in UTC+08:00.")
    late = block(text, "Overdue reminders")
    assert "Missed" in late and "2026-12-27T07:00:00+08:00 · **Early**" in late and "Long ago" not in late
    assert "long text" not in text  # titles only
    tasks = block(text, "Overdue tasks")
    assert "rent" in tasks and "shop" not in tasks and "done" not in text
    assert text.index("Overdue tasks:") < text.index("Reminders:")
    soon = block(text, "Reminders")
    assert "2026-12-27T09:00:00+08:00 · **Dentist**" in soon and "Early" not in soon and "Long ago" not in soon
    assert "**Put away**" in soon and "· archived" in soon  # its notification still comes
    assert "shop" in block(text, "Tasks due") and "cook" not in text and "archived thing" not in text


def test_agenda_days(ask, december):
    # Another day: only what is due then, and nothing overdue.
    text = ask("agenda", start="2026-12-28T00:00:00+08:00", end="2026-12-29T00:00:00+08:00")
    assert "cook" in block(text, "Tasks due") and not re.search("Overdue|shop|clean|rent", text)
    assert ask("agenda", start="2026-12-28", end="2026-12-28").count("- [ ]") == 1  # a plain day is that whole day
    # An offset on one of the two counts for both.
    for dates in (dict(start="2026-12-28T00:00:00+08:00", end="2026-12-28"),
                  dict(start="2026-12-28", end="2026-12-28T23:00:00+08:00")):
        text = ask("agenda", **dates)
        assert text.startswith("Agenda 2026-12-28 to 2026-12-28. ") and "UTC+08:00" in text, dates
    # Only the date given: nothing between midnight in UTC and now is lost, and it says how to do better.
    text = ask("agenda", today="2026-12-27")
    assert "Agenda 2026-12-27 to 2027-01-02. Today is 2026-12-27. Times are in UTC." in text
    assert "rent" in block(text, "Overdue tasks") and "Early" in block(text, "Overdue reminders")
    assert "Dentist" in block(text, "Reminders") and "UTC offset" in text
    # Nothing given: today in UTC.
    text = ask("agenda")
    assert "Today is 2026-12-26." in text and "shop" in block(text, "Tasks due")
    assert "Nothing there." in ask("agenda", start="2030-01-01T00:00:00Z")


def test_days_across_the_change_to_summer_time(ask, client, user_h):
    """Berlin is at +01:00 until 28 March 2027 and at +02:00 from then on."""
    new_note(client, user_h, title="Night", content="", reminder_at="2027-03-30T00:30:00+02:00")
    new_note(client, user_h, title="Last", content="", reminder_at="2027-04-03T23:30:00+02:00")
    new_note(client, user_h, title="After", content="", reminder_at="2027-04-04T00:30:00+02:00")
    berlin = dict(time_zone="Europe/Berlin")
    # Seven days from midnight are seven days there, though this week has an hour less.
    for dates in (dict(start="2027-03-28", end="2027-04-03"), dict(start="2027-03-28T00:00:00+01:00"), dict(today="2027-03-28")):
        text = ask("agenda", **dates, **berlin)
        assert text.startswith("Agenda 2027-03-28 to 2027-04-03. ") and "Times are in Europe/Berlin." in text, dates
        if "today" not in dates:
            assert "2027-03-30T00:30:00+02:00 · **Night**" in text and "2027-04-03T23:30:00+02:00 · **Last**" in text, dates
            assert "After" not in text and "UTC offset" not in text, dates
    text = ask("list_reminders", start="2027-03-30", end="2027-04-03", **berlin)
    assert "reminder: 2027-03-30T00:30:00+02:00" in text and "Last" in text and "After" not in text


@pytest.fixture
def slim_image():
    """The server's image has the system's zones without their old names. Those come from the tzdata package."""
    zoneinfo.reset_tzpath(to=())
    zoneinfo.ZoneInfo.clear_cache()
    yield
    zoneinfo.reset_tzpath()
    zoneinfo.ZoneInfo.clear_cache()


@pytest.mark.parametrize("name, offset", [("Asia/Calcutta", "+05:30"), ("Asia/Saigon", "+07:00"), ("Europe/Kiev", "+02:00")])
def test_the_old_names_browsers_still_give(ask, client, user_h, slim_image, name, offset):
    new_note(client, user_h, title="Tea", content="", reminder_at="2026-12-29T03:00:00Z")
    text = ask("agenda", start="2026-12-29", end="2026-12-29", time_zone=name)
    assert f"{offset} · **Tea**" in text and f"Times are in {name}." in text


def test_reminders_of_one_day(ask, client, user_h):
    for day, hour in ((28, 23), (29, 7), (29, 22), (30, 7)):
        new_note(client, user_h, title=f"{day} {hour}:00", content="", reminder_at=f"2026-12-{day}T{hour:02}:00:00+08:00")

    def listed(**dates):
        text = ask("list_reminders", **dates)
        return re.findall(r"\*\*(.*?)\*\*", text), text
    for dates in (dict(start="2026-12-29T00:00:00+08:00", end="2026-12-29"),
                  dict(start="2026-12-29", end="2026-12-29T23:59:00+08:00"),
                  dict(start="2026-12-29", end="2026-12-29", time_zone="Asia/Singapore")):
        names, text = listed(**dates)
        assert names == ["29 7:00", "29 22:00"], dates
        assert "reminder: 2026-12-29T07:00:00+08:00" in text and "UTC offset" not in text, dates
    # Days in UTC, for want of anything better, and it says so. Also when there is nothing.
    names, text = listed(start="2026-12-29", end="2026-12-29")
    assert names == ["29 22:00", "30 7:00"] and "UTC offset" in text
    assert "UTC offset" in listed(start="2030-01-01", end="2030-01-01")[1]


def test_long_answers_are_cut_and_say_so(app, ask, client, user_h, monkeypatch):
    now = utcnow()
    for i in range(8):
        lines = [f"- [ ] task {i}.{k} 📅 {(now + timedelta(days=k % 3 - 1)).date()}" for k in range(30)]
        new_note(client, user_h, title=f"Project {i} " + "with a long name " * 5, content="\n".join(lines))
    with app.app_context():
        uid = User.query.filter_by(username="alice").one().id
        for i in range(80):
            db.session.add(Note(id=f"00000000-0000-0000-0000-{i:012}", user_id=uid, title=f"R{i}", content="x" * 500,
                                tags_json="[]", reminder_at=now + timedelta(hours=i - 40),
                                deleted_at=None if i < 60 else now))
        db.session.commit()
    text = ask("agenda")
    assert len(text) < 30_000
    for title in ("Overdue reminders", "Overdue tasks", "Tasks due", "Notes created or edited"):
        lines = block(text, title).split("\n")[1:]
        assert len(lines) == 31 and re.match(r"- …and \d+ more: .*use (list_|search_)\w+ with", lines[-1]), title
    assert "- …and 50 more: " in block(text, "Overdue tasks")  # 80 were due yesterday
    # What the last line says works, and gives the rest.
    due = re.search(r"due_before=(\S+)", block(text, "Overdue tasks")).group(1)
    assert ask("list_tasks", due_before=due, limit=300).startswith("80 task(s)")

    first = ask("list_reminders", start=(now - timedelta(days=5)).isoformat())
    assert first.startswith("60 note(s)") and "40 more. Call again with cursor=20." in first
    last = ask("list_reminders", start=(now - timedelta(days=5)).isoformat(), cursor=40)
    assert "R59" in last and "more. Call again" not in last
    trash = ask("list_trash", limit=15)
    assert trash.count("deleted for good after") == 15 and "5 more. Call again with cursor=15." in trash
    assert "Nothing from 50 on: there are 20 in all." == ask("list_trash", cursor=50)


# ---- long texts ------------------------------------------------------------------

def test_reading_on_in_long_texts(app, ask, client, user_h):
    n = new_note(client, user_h, title="Long", content="".join(f"{i:07}\n" for i in range(5000)))  # 40,000
    ask("append_to_note", note_id=n["id"], text="END")
    vid = int(re.search(r"version (\d+)", ask("list_versions", note_id=n["id"])).group(1))
    text = ask("get_version", note_id=n["id"], version_id=vid)
    assert "[20000 more characters. Call get_version(" in text and "with offset=20000 to read on.]" in text
    assert "0004999" in ask("get_version", note_id=n["id"], version_id=vid, offset=20000)
    assert "Nothing from 99999 on" in ask("get_version", note_id=n["id"], version_id=vid, offset=99999)
    assert "END" in ask("get_note", note_id=n["id"], offset=40000)
    several = ask("get_notes", note_ids=[n["id"]])
    offset = int(re.search(r"with offset=(\d+)", several).group(1))
    assert offset == 10000 and f"\n{offset // 8:07}\n" in "\n" + ask("get_note", note_id=n["id"], offset=offset)

    confirmed, err = confirm_call(ask, "publish_template", note_id=n["id"])
    tid = re.search(r"template `([^`]+)`", confirmed).group(1)
    assert "with offset=20000" in ask("get_marketplace_template", template_id=tid)
    assert "END" in ask("get_marketplace_template", template_id=tid, offset=40000)

    for i in range(25):
        new_note(client, user_h, title=f"T{i}", content="x", is_template=True)
    assert "5 more. Call again with cursor=20." in ask("list_templates")
    assert ask("list_templates", cursor=20).count("- **T") == 5


def confirm_call(ask, name, **args):
    text = ask(name, **args)
    return ask(name, confirm_token=re.search(r'confirm_token="([^"]+)"', text).group(1), **args), text


# ---- writing ---------------------------------------------------------------------

SETUP = """# Guide
## Install
```bash
# install deps
npm i
```

## Use
~~~~
~~~
# not closed yet
~~~~
### Deep
text
"""


def test_a_comment_in_code_is_not_a_heading(ask, client, user_h):
    n = new_note(client, user_h, title="Guide", content=SETUP)
    ask("append_to_note", note_id=n["id"], under_heading="Install", text="- [ ] new step")
    assert "npm i\n```\n- [ ] new step\n\n## Use" in content(client, user_h, n)
    ask("append_to_note", note_id=n["id"], under_heading="## use", text="last")
    assert content(client, user_h, n).endswith("### Deep\ntext\nlast\n")
    text = ask.wrong("append_to_note", note_id=n["id"], under_heading="install deps", text="x")
    assert text.endswith("Headings: Guide, Install, Use, Deep")
    # A line of ``` with more after it isn't a code block's start.
    n = new_note(client, user_h, title="Inline", content="# A\n```x``` y\n# B\nb")
    ask("append_to_note", note_id=n["id"], under_heading="A", text="a")
    assert content(client, user_h, n) == "# A\n```x``` y\na\n\n# B\nb"


def test_heading_names(ask, client, user_h):
    n = new_note(client, user_h, title="N", content="# C#\n## Closed ##\n## Next\n# a" + " " * 90_000 + "b\n" + "`" * 90_000 + "x")
    start = time.perf_counter()
    ask("append_to_note", note_id=n["id"], under_heading="C#", text="one")
    ask("append_to_note", note_id=n["id"], under_heading="closed", text="two")
    assert content(client, user_h, n).startswith("# C#\n## Closed ##\ntwo\n\n## Next\none\n\n# a ")
    assert time.perf_counter() - start < 5  # a long run of spaces must not hold up the server


def test_empty_text_is_refused(app, ask, client, user_h):
    n = new_note(client, user_h, title="N", content="x")
    assert "text is empty" in ask.wrong("append_to_note", note_id=n["id"], text="\n \n")
    with app.app_context():
        assert NoteVersion.query.count() == 0


def test_properties_change_on_all_notes_or_none(app, ask, client, user_h):
    a, b, c = (new_note(client, user_h, title=t, content="x", tags=["Old", "keep"]) for t in "abc")
    client.delete(f"/api/notes/{c['id']}", headers=user_h)
    text = ask.wrong("set_note_properties", note_ids=[a["id"], NO_NOTE, b["id"], c["id"]], add_labels=["X"])
    assert "Nothing was changed" in text and f"{NO_NOTE}: Note not found" in text and f"{c['id']}: That note is in the trash" in text
    with app.app_context():
        assert not Note.query.filter(Note.tags_json.like("%X%")).count()
    ask("set_note_properties", note_ids=[a["id"], b["id"]], add_labels=["X"], remove_labels=["old "], is_template=True,
        color="Teal", pinned=True)
    since = client.get("/api/notes?since=2000-01-01T00:00:00Z", headers=user_h).get_json()["notes"]
    for n in since:
        if n["title"] in "ab":
            assert (n["tags"], n["is_template"], n["color"], n["pinned"]) == (["keep", "X"], True, "teal", True)
            assert n["updated_at"] > a["updated_at"] and n["edited_at"] in (a["edited_at"], b["edited_at"])
    # Only the template flag: other devices must hear of that as well, and the colour is no newer for it.
    before = client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()["updated_at"]
    with app.app_context():
        coloured = db.session.get(Note, a["id"]).settings_at
    ask("set_note_properties", note_ids=[a["id"]], is_template=False)
    after = client.get(f"/api/notes/{a['id']}", headers=user_h).get_json()
    assert after["is_template"] is False and after["updated_at"] > before
    with app.app_context():
        assert db.session.get(Note, a["id"]).settings_at == coloured


def test_someone_elses_note_is_not_made_a_template(ask, client, user_h):
    from .conftest import login
    bob = login(client, *_make_user(client, "bob"))
    mine = new_note(client, user_h, title="Mine", content="x")
    theirs = new_note(client, bob, title="Theirs", content="x")
    client.post(f"/api/notes/{theirs['id']}/collaborators", headers=bob, json={"username": "alice", "permission": "edit"})
    text = ask.wrong("set_note_properties", note_ids=[mine["id"], theirs["id"]], is_template=True)
    assert f"{theirs['id']}: only its owner" in text
    assert client.get(f"/api/notes/{mine['id']}", headers=user_h).get_json()["is_template"] is False


def test_colours_the_app_has(ask, client, user_h):
    n = new_note(client, user_h, title="N", content="x")

    def color():
        return client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["color"]
    assert "The colour is amber, the nearest Notes has to yellow." in ask(
        "set_note_properties", note_ids=[n["id"]], color="Yellow")
    assert color() == "amber"
    assert "colour is" not in ask("set_note_properties", note_ids=[n["id"]], color=" RED ")
    assert color() == "red"
    text = ask.wrong("set_note_properties", note_ids=[n["id"]], color="#ff0000")
    assert "red, amber, green, teal, blue, purple, grey" in text and color() == "red"
    ask("set_note_properties", note_ids=[n["id"]], color="none")
    assert color() is None
    assert "nearest Notes has to orange" in ask("create_note", title="x", color="orange")


# ---- tasks -----------------------------------------------------------------------

@pytest.mark.parametrize("text, due, rest", [
    ("牛乳 📅 2026-12-27に買う", "2026-12-27", "牛乳に買う"),
    ("牛乳📅2026-12-28まで", "2026-12-28", "牛乳まで"),
    ("牛乳due:2026-12-28", "2026-12-28", "牛乳"),
    ("卵 📅　2026-12-29 まで", "2026-12-29", "卵 まで"),
    ("a 📅 2026-12-291", None, "a 📅 2026-12-291"),
    ("overdue:2026-12-29", None, "overdue:2026-12-29"),
    ("a due: 2026-12-29, b", "2026-12-29", "a, b"),
])
def test_due_date_next_to_other_text(text, due, rest):
    assert tk.parse_due(text) == (due, rest)


def test_update_task(app, ask, client, user_h):
    n = new_note(client, user_h, title="Shop", content="- [ ] Milk\n- [ ] Eggs 📅 2026-12-20\n\nParty\n- [ ] Milk\n"
                                                       "```\n- [ ] Milk\n```")
    # Two items read the same: it asks which, and line settles it.
    assert "2 items read like that: line 0 (open), line 4 (open)" in ask.wrong("update_task", note_id=n["id"], text="Milk", done=True)
    assert ask("update_task", note_id=n["id"], text="Milk", line=4, done=True) \
        == 'Line 4 of "Shop" now reads: - [x] Milk\nThe same text is also on line 0 (open).'
    assert "- [ ] Milk 📅 2026-12-28\n" in ask("update_task", note_id=n["id"], text="Milk", line=0, due="2026-12-28")
    # As list_tasks shows it, or the whole line; with a date or without.
    ask("update_task", note_id=n["id"], text="- [ ] Eggs 📅 2026-12-20", done=True, due="none")
    assert content(client, user_h, n).startswith("- [ ] Milk 📅 2026-12-28\n- [x] Eggs\n\nParty\n- [x] Milk\n```\n- [ ] Milk")
    # The note moved on since the list was read: the item is found again, or it says so.
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"content": "new\n" + content(client, user_h, n)})
    assert "Line 2" in ask("update_task", note_id=n["id"], text="Eggs", line=1, done=False)
    assert "call list_tasks" in ask.wrong("update_task", note_id=n["id"], text="Bread", line=1, done=True)
    assert "Give done or due" in ask.wrong("update_task", note_id=n["id"], text="Eggs")
    with app.app_context():
        assert all(v.source == "test (access token)" for v in NoteVersion.query.all() if v.source)
        assert NoteVersion.query.filter(NoteVersion.source.isnot(None)).count() >= 4  # the user can take each one back


def test_two_tasks_that_read_the_same(ask, client, user_h):
    """Last week's Milk is ticked, this week's isn't, and five new lines at the top moved both of them."""
    text = "\n" * 5 + "Last week\n- [x] Milk 📅 2026-12-20\n\nThis week\n- [ ] Eggs\n\n- [ ] Milk\n"  # lines 6 and 11
    n = new_note(client, user_h, title="Shop", content=text)

    def tick(expected=text, how=ask, **args):
        said = how("update_task", note_id=n["id"], **{"done": True, "text": "Milk", **args})
        assert content(client, user_h, n) == expected, said
        return said
    # Line 6 was this week's when the app read the list. It isn't told that it ticked something.
    said = tick(line=6)
    assert said.startswith('Nothing changed: line 6 of "Shop" already reads: - [x] Milk') and "line 11 (open)" in said
    # The whole line fits the other one, and a line that isn't there any more fits neither: it asks, with what differs.
    both = "2 items read like that: line 6 (ticked, due 2026-12-20), line 11 (open). Say which one with line."
    assert both in tick(how=ask.wrong, line=6, text="- [ ] Milk")
    assert both in tick(how=ask.wrong, line=6, text="- [ ] Milk", done=None, due="2026-12-28")
    assert both in tick(how=ask.wrong, line=99)
    # Only one can be meant.
    done = text.replace("[ ] Milk", "[x] Milk")
    assert 'Line 11 of "Shop" now reads: - [x] Milk\n' in tick(done, line=8, text="- [ ] Milk")
    # Asked again, because the answer got lost: the same item, and no other one.
    assert "Nothing changed: line 11" in tick(done, line=11, text="- [ ] Milk")
    assert "Line 6" in tick(done.replace(" 📅 2026-12-20", ""), line=99, text="Milk 📅 2026-12-20", done=None, due="none")


def test_archived_notes_have_no_tasks(ask, client, user_h):
    from .conftest import login
    bob = login(client, *_make_user(client, "bob"))
    new_note(client, user_h, title="Finished", content="- [ ] leftover 📅 2026-12-01", archived=True)
    shared = new_note(client, bob, title="Ours", content="- [ ] together")
    client.post(f"/api/notes/{shared['id']}/collaborators", headers=bob, json={"username": "alice", "permission": "edit"})
    assert "leftover" not in ask("list_tasks") and "together" in ask("list_tasks")
    # A shared note counts as archived when this person archived it, whatever its owner did.
    client.patch(f"/api/notes/{shared['id']}", headers=bob, json={"archived": True})
    assert "together" in ask("list_tasks")
    client.patch(f"/api/notes/{shared['id']}/mine", headers=user_h, json={"archived": True})
    assert "together" not in ask("list_tasks")


# ---- finding and reading -----------------------------------------------------------

def test_find_note_by_its_exact_title(ask, client, user_h):
    old = new_note(client, user_h, title="Meeting", content="x")
    for i in range(60):
        new_note(client, user_h, title=f"Meeting {i}", content="x")
    new_note(client, user_h, title="Packing list", content="socks")
    new_note(client, user_h, title="Ｃａｆé ÜBUNG", content="x")
    new_note(client, user_h, title="Secret meeting", content="x", locked=True)
    text = ask("find_note", title=" meeting ")
    exact, containing = text.split("\n\n")
    assert exact.startswith("Exact title match:") and old["id"] in exact and exact.count("- **") == 1
    assert containing.count("- **") == 10 and "…and 50 more: " in containing and "search_notes" in containing
    assert "Packing list" in ask("find_note", title="my packing list").split("\n")[1]
    assert "Exact title match" in ask("find_note", title="café übung")
    assert "Exact title match" not in ask("find_note", title="secret meeting")  # a locked note's title is a secret
    assert "notes mentioning those words" in ask("find_note", title="socks")
    assert "No note titled like" in ask("find_note", title="zebra")


def test_find_note_stays_in_its_labels(client, user_h, mcp_client):  # noqa: F811
    new_note(client, user_h, title="Plan", content="x", tags=["home"])
    new_note(client, user_h, title="Plan B", content="x", tags=["work/x"])
    r = client.post("/api/mcp/tokens", headers=user_h, json={"name": "t", "days": 30, "label_limit": ["work"]})
    text, _ = call(mcp_client, r.get_json()["token"], "find_note", title="plan")
    assert "Plan B" in text and "Exact" not in text


def test_search_shows_where_the_word_is(app, ask, client, user_h):
    long = new_note(client, user_h, title="Animals", content="cat dog " * 500 + "the Zebra ran " + "bird " * 500)
    pic = new_note(client, user_h, title="Ticket", content="A picture")
    with app.app_context():
        db.session.get(Note, pic["id"]).ocr_text = "BOARDING PASS\nGATE 22 zebra lounge\n" + "SEAT 14A " * 3000
        db.session.commit()
    text = ask("search_notes", query="zebra")
    assert "\n  …" in text and "the Zebra ran bird" in text and "\n  in a picture: BOARDING PASS GATE 22 zebra lounge" in text
    assert "\n  cat dog cat" in ask("search_notes", query="animals")  # found in the title: the start, as in a list
    # get_note reads the pictures' text out, and says it isn't part of the note.
    text = ask("get_note", note_id=pic["id"])
    assert "A picture\n\n[Not part of the note: the text Notes read in its pictures]\nBOARDING PASS" in text
    assert "SEAT 14A" in ask("get_note", note_id=pic["id"], offset=int(re.search(r"offset=(\d+)", text).group(1)))
    assert long["id"]


def test_get_note_says_who_can_see_it(ask, client, user_h):
    _make_user(client, "bob")
    n = new_note(client, user_h, title="N", content="x", tags=["Book/One"])
    assert "seen by: only the user\n" in ask("get_note", note_id=n["id"])
    client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "view"})
    share = client.post(f"/api/notes/{n['id']}/share", headers=user_h).get_json()
    client.post("/api/notebooks", headers=user_h, json={"label": "Book", "title": "My Book"})
    line = next(x for x in ask("get_note", note_id=n["id"]).split("\n") if x.startswith("seen by: "))
    assert "bob (view only)" in line and share["share_id"] in line
    assert 'public notebook "My Book" https://notes.cat2.link/u/alice/book' in line
    # Archived notes aren't in a notebook, and someone it is shared with isn't told who else has it.
    client.patch(f"/api/notes/{n['id']}", headers=user_h, json={"archived": True})
    assert "My Book" not in ask("get_note", note_id=n["id"])


def test_who_else_has_a_shared_note_is_the_owners_to_know(client, user_h, mcp_client):  # noqa: F811
    from .conftest import login
    bob = login(client, *_make_user(client, "bob"))
    _make_user(client, "carol")
    n = new_note(client, user_h, title="N", content="x")
    for name in ("bob", "carol"):
        client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": name, "permission": "view"})
    text, _ = call(mcp_client, pat(client, bob), "get_note", note_id=n["id"])
    assert "shared by alice (view only)" in text and "carol" not in text


def test_edited_is_when_the_text_changed(app, ask, client, user_h):
    n = new_note(client, user_h, title="N", content="x")
    with app.app_context():
        note = db.session.get(Note, n["id"])
        note.edited_at = datetime(2026, 1, 2, 3, 4, 5)
        db.session.commit()
    text = ask("get_note", note_id=n["id"])
    assert "edited: 2026-01-02T03:04:05Z" in text and f"updated_at: {n['updated_at']}" in text
    assert "· edited 2026-01-02T03:04:05Z" in ask("list_notes") and "updated" not in ask("list_notes")


# ---- confirming ------------------------------------------------------------------

def test_a_confirmation_covers_the_notes_that_were_shown(app, ask, client, user_h):
    new_note(client, user_h, title="A1", content="x", tags=["t"])
    text = ask("update_notes_matching", label="t", add_labels=["public"])
    token = re.search(r'confirm_token="([^"]+)"', text).group(1)
    new_note(client, user_h, title="A2", content="x", tags=["t"])
    text = ask("update_notes_matching", label="t", add_labels=["public"], confirm_token=token)
    assert "no longer what the last preview said" in text and "on 2 note(s): " in text and "A2" in text
    with app.app_context():
        assert not Note.query.filter(Note.tags_json.like("%public%")).count()
    token = re.search(r'confirm_token="([^"]+)"', text).group(1)
    assert "Changed 2 note(s)" in ask("update_notes_matching", label="t", add_labels=["public"], confirm_token=token)
    assert "already look like that" in ask("update_notes_matching", label="t", add_labels=["Public"])


def test_a_confirmation_works_once(ask, client, user_h, mcp_client, token):  # noqa: F811
    n = new_note(client, user_h, title="N", content="x")
    preview = ask("share_note", note_id=n["id"], public_link=True)
    once = re.search(r'confirm_token="([^"]+)"', preview).group(1)
    ask("share_note", note_id=n["id"], public_link=True, confirm_token=once)
    client.delete(f"/api/notes/{n['id']}/share", headers=user_h)
    assert "was used already" in ask.wrong("share_note", note_id=n["id"], public_link=True, confirm_token=once)
    assert client.get(f"/api/notes/{n['id']}", headers=user_h).get_json()["share_id"] is None
    # Straight away again, with a new preview: that is another confirmation.
    assert confirm(mcp_client, token, "share_note", note_id=n["id"], public_link=True)[1] is False


def test_a_confirmation_is_for_what_the_preview_said(ask, client, user_h):
    _make_user(client, "bob")
    n = new_note(client, user_h, title="N", content="x")
    preview = ask("share_note", note_id=n["id"], username="bob")
    once = re.search(r'confirm_token="([^"]+)"', preview).group(1)
    assert "lets bob read it" in preview
    r = client.post(f"/api/notes/{n['id']}/collaborators", headers=user_h, json={"username": "bob", "permission": "edit"})
    assert r.status_code in (200, 201)  # the user did it in the app in the meantime, and let bob edit
    text = ask("share_note", note_id=n["id"], username="bob", confirm_token=once)
    assert "Nothing has changed yet" in text and "changes bob's access from edit to view" in text
    assert "bob (can edit)" in ask("get_note", note_id=n["id"])


def test_a_preview_finds_out_what_would_fail(ask, client, user_h):
    _make_user(client, "bob")
    n = new_note(client, user_h, title="N", content="x", tags=["Book"])
    assert 'no Notes user called "nobody-xyz"' in ask.wrong("share_note", note_id=n["id"], username="nobody-xyz")
    assert "already" in ask.wrong("share_note", note_id=n["id"], username="Alice")
    assert "no public link" in ask.wrong("unshare_note", note_id=n["id"], public_link=True)
    confirm_call(ask, "share_note", note_id=n["id"], username="bob")
    assert "nothing to change, bob can already read it" in ask("share_note", note_id=n["id"], username="bob")
    assert "changes bob's access from view to edit" in ask("share_note", note_id=n["id"], username="bob", permission="edit")

    assert "none carries the label" in ask.wrong("publish_notebook", label="Nope")
    assert "slug may only use" in ask.wrong("publish_notebook", label="Book", slug="my book!")
    done, preview = confirm_call(ask, "publish_notebook", label="Book")
    assert "https://notes.cat2.link/u/alice/book" in preview and "1 note(s) now: N;" in preview
    assert "already have a notebook at that address" in ask.wrong("publish_notebook", label="Book")

    empty = new_note(client, user_h, title="Empty", content=" ")
    assert "content is required" in ask.wrong("publish_template", note_id=empty["id"])
    client.delete(f"/api/notes/{n['id']}", headers=user_h)
    assert "in the trash" in ask.wrong("share_note", note_id=n["id"], public_link=True)


# ---- pictures --------------------------------------------------------------------

def test_a_refused_picture_is_not_kept(app, ask, client, user_h):
    def used():
        return client.get("/api/auth/me", headers=user_h).get_json()["storage_used"]
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\0" * 900
    heic = b"\0\0\0\x18ftypheic" + b"\0" * 900
    tiff = io.BytesIO()
    PILImage.new("RGB", (4, 4), "red").save(tiff, "TIFF")
    for data in (wav, heic, b"%PDF-1.7 hello", tiff.getvalue(), b"plain text"):
        text = ask.wrong("upload_image", data_base64=base64.b64encode(data).decode())
        assert text.endswith("Only PNG, JPEG, GIF and WebP pictures can be uploaded here")
    assert used() == 0
    assert "at most 10 MB" in ask.wrong("upload_image", data_base64="A" * 14_100_000)


def test_a_picture_of_nine_megabytes_arrives(ask):
    big = io.BytesIO()
    PILImage.effect_noise((1750, 1750), 100).convert("RGB").save(big, "PNG", compress_level=0)
    assert 9_000_000 < len(big.getvalue()) < 10 * 1024 * 1024
    assert "Uploaded" in ask("upload_image", data_base64=base64.b64encode(big.getvalue()).decode())


# ---- features the user switched off ------------------------------------------------

def test_switched_off_features_are_not_offered(app, ask, client, user_h, mcp_client, token):  # noqa: F811
    def prompts():
        return {p["name"] for p in rpc(mcp_client, token, "prompts/list").json()["result"]["prompts"]}
    everything = prompts()
    for module, name in (("reminders", "weekly_review"), ("calendar", "daily_plan"), ("templates", "meeting_notes"),
                         ("notebooks", "notebook_chapter")):
        client.put(f"/api/modules/{module}", headers=user_h, json={"enabled": False})
        assert everything - prompts() == {name}, module
        client.put(f"/api/modules/{module}", headers=user_h, json={"enabled": True})
    client.put("/api/modules/reminders", headers=user_h, json={"enabled": False})
    text = ask.wrong("create_note", title="x", reminder_at="2026-12-27T09:00:00Z")
    assert "Reminders are turned off" in text
    with app.app_context():
        assert Note.query.count() == 0
    client.put("/api/modules/tasks", headers=user_h, json={"enabled": False})
    assert "update_task" not in {t["name"] for t in rpc(mcp_client, token, "tools/list").json()["result"]["tools"]}


def test_every_prompt_module_exists(app):
    from app.modules import MODULES
    from mcp_server.tools import PROMPT_MODULE
    assert set(PROMPT_MODULE.values()) <= set(MODULES)
