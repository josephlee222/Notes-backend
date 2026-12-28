"""When a reminder that repeats rings next (app/repeat.py)."""
import json
from datetime import datetime
from pathlib import Path

import pytest

from app import repeat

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
