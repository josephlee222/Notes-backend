"""Reminders that repeat: how a rule is written, and when it rings next.

A rule is one line of iCalendar's own words (RFC 5545), kept in reminder_repeat next to reminder_at, the time it rings next:

    FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;DTSTART=20261228T090000;TZID=Asia/Singapore

DTSTART, on the clocks of TZID, is the day the rule counts from and the time of day it rings at, whatever summer time does.
It also says the day of a monthly or yearly one; in a month without that day it rings on the last (iCalendar would skip
the month). The web app has the same in src/repeat.js, and both are held to the same cases (tests/repeat_cases.json).
"""
import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
RULE = re.compile(r"FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(?:;INTERVAL=([1-9]\d?))?"
                  r"(?:;BYDAY=([A-Z]{2}(?:,[A-Z]{2}){0,6}))?;DTSTART=(\d{8}T\d{4})00;TZID=([A-Za-z0-9_+/-]{1,64})")
MAX_RULE = 160  # characters, for the database
DAY = timedelta(days=1)


@dataclass(frozen=True)
class Rule:
    freq: str
    every: int  # 2 with WEEKLY: every other week
    days: tuple  # of a weekly one, 0 is Monday; else empty
    start: datetime  # on the clocks of zone
    zone: str

    def __str__(self):
        every = f";INTERVAL={self.every}" if self.every > 1 else ""
        days = f";BYDAY={','.join(DAYS[d] for d in self.days)}" if self.days else ""
        return f"FREQ={self.freq}{every}{days};DTSTART={self.start:%Y%m%dT%H%M}00;TZID={self.zone}"


@lru_cache(maxsize=1024)
def parse(text):
    """The Rule a line says, or None when it isn't one."""
    m = RULE.fullmatch(text or "")
    if not m:
        return None
    freq, every, days, start, zone = m.groups()
    try:
        start = datetime.strptime(start, "%Y%m%dT%H%M")
        ZoneInfo(zone)
        days = tuple(sorted({DAYS.index(d) for d in days.split(",")})) if days else ()
    except (KeyError, ValueError, OSError):  # (OSError: "Europe" alone is a folder)
        return None
    if (freq == "WEEKLY") != bool(days) or not 1970 <= start.year <= 2200:
        return None
    return Rule(freq, int(every or 1), days, start, zone)


def _days_from(rule, first):
    """The days the rule rings on, from the day `first` on, without end."""
    start = rule.start.date()
    first = max(first, start)
    if rule.freq == "DAILY":
        day = start + -(-(first - start).days // rule.every) * rule.every * DAY
        while True:
            yield day
            day += rule.every * DAY
    elif rule.freq == "WEEKLY":
        week = start - start.weekday() * DAY  # weeks start on Monday
        week += (first - week).days // 7 // rule.every * rule.every * 7 * DAY
        while True:
            yield from (day for d in rule.days if (day := week + d * DAY) >= first)
            week += rule.every * 7 * DAY
    else:
        step = rule.every * (12 if rule.freq == "YEARLY" else 1)
        months = (first.year - start.year) * 12 + first.month - start.month
        month = start.year * 12 + start.month - 1 + months // step * step
        while True:
            y, m = month // 12, month % 12 + 1
            day = date(y, m, min(start.day, calendar.monthrange(y, m)[1]))
            if day >= first:
                yield day
            month += step


def next_time(rule, after):
    """The first time the rule rings after `after`. Both as they are stored: UTC, without a zone."""
    zone = ZoneInfo(rule.zone)
    clock = time(rule.start.hour, rule.start.minute, tzinfo=zone)  # one the clocks skip rings an hour later that day
    here = after.replace(tzinfo=timezone.utc).astimezone(zone).date()
    for day in _days_from(rule, here - DAY):
        at = datetime.combine(day, clock).astimezone(timezone.utc).replace(tzinfo=None)
        if at > after:
            return at


def rings_at(rule, at):
    """Whether `at` is one of the rule's times (and not one a reminder was moved or snoozed to)."""
    return next_time(rule, at - timedelta(seconds=1)) == at
