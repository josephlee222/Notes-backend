"""When a reminder that repeats rings next (app/repeat.py)."""
import json
from datetime import datetime
from pathlib import Path

import pytest

from app import repeat
from app.repeat_words import in_words

# The same cases as the web app's (Notes-frontend src/repeat.cases.json).
CASES = json.loads(Path(__file__).with_name("repeat_cases.json").read_text("utf-8"))


def stored(value):
    return datetime.fromisoformat(value.replace("Z", ""))


@pytest.mark.parametrize("case", CASES["times"], ids=lambda c: c["name"])
def test_next_time(case):
    rule, at = repeat.parse(case["rule"]), stored(case["after"])
    for expected in case["next"]:
        at = repeat.next_time(rule, at)
        assert at == stored(expected)
        assert repeat.rings_at(rule, at)
    assert str(rule) == case["rule"]


@pytest.mark.parametrize("text, canonical", CASES["written"])
def test_a_rule_is_written_one_way(text, canonical):
    assert str(repeat.parse(text)) == canonical


@pytest.mark.parametrize("text", CASES["no_rules"])
def test_what_is_no_rule(text):
    assert repeat.parse(text) is None


def test_a_moved_reminder_is_not_one_of_its_times():
    rule = repeat.parse("FREQ=DAILY;DTSTART=20261228T090000;TZID=Asia/Singapore")
    assert not repeat.rings_at(rule, datetime(2026, 12, 29, 2))
    assert not repeat.rings_at(rule, datetime(2026, 12, 27, 1))  # before it began


def test_a_rule_in_words():
    """What AI apps are told, and the same on a card."""
    def words(freq, start="20240229T0705"):
        rule = f"FREQ={freq};DTSTART={start}00;TZID=Europe/Berlin"
        full, short = in_words(rule), in_words(rule, short=True)
        assert full.endswith(" at 07:05 (Europe/Berlin)")
        return full.removesuffix(" at 07:05 (Europe/Berlin)"), short
    for freq, said in (("DAILY", "every day"), ("DAILY;INTERVAL=3", "every 3 days"), ("WEEKLY;BYDAY=TH", "every week on Thursday"),
                       ("WEEKLY;INTERVAL=2;BYDAY=TH,MO,TU", "every 2 weeks on Monday, Tuesday and Thursday"),
                       ("WEEKLY;BYDAY=MO,TU,WE,TH,FR", "every weekday"), ("YEARLY;INTERVAL=4", "every 4 years on 29 February")):
        assert words(freq)[1] == said and words(freq)[0].startswith(said)
    assert words("MONTHLY", "20260131T0705") == ("every month on day 31 (the last day in shorter months)", "every month on day 31")
    assert words("YEARLY")[0] == "every year on 29 February (28 in other years)"
    assert in_words(None) == in_words("every day") == ""
