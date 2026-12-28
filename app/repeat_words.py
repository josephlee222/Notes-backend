"""What a repeating reminder is called: in the answers to AI apps, and in what they ask for (app/repeat.py is the rule itself)."""
import calendar
import re

from . import repeat

WEEKDAYS = (0, 1, 2, 3, 4)
UNITS = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}
# The names an AI app may use for the usual ones.
NAMES = {"daily": "FREQ=DAILY", "weekdays": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "weekly": "FREQ=WEEKLY",
         "monthly": "FREQ=MONTHLY", "yearly": "FREQ=YEARLY"}
PARTS = re.compile(r"(?:RRULE:)?FREQ=([A-Z]+)((?:;(?:INTERVAL|BYDAY)=[A-Z0-9,]+)*)", re.I)


def in_words(text, short=False):
    """How a stored rule repeats: "every 2 weeks on Monday and Thursday at 09:00 (Asia/Singapore)". "" when there is none.
    short: for a line on a card, which shows the time itself: without that, and without what happens in shorter months."""
    rule = repeat.parse(text)
    if not rule:
        return ""
    day, unit = rule.start.day, UNITS[rule.freq]
    if rule.every == 1 and rule.days == WEEKDAYS:
        out = "every weekday"
    else:
        out = f"every {unit}" if rule.every == 1 else f"every {rule.every} {unit}s"
        if rule.days:
            *most, last = (calendar.day_name[d] for d in rule.days)
            out += f" on {', '.join(most)} and {last}" if most else f" on {last}"
        elif unit == "month":
            out += f" on day {day}" + " (the last day in shorter months)" * (day > 28 and not short)
        elif unit == "year":
            out += f" on {day} {calendar.month_name[rule.start.month]}"
            out += " (28 in other years)" * ((rule.start.month, day) == (2, 29) and not short)
    return out if short else out + f" at {rule.start:%H:%M} ({rule.zone})"


def rule_from(asked, start):
    """The Rule for one of the NAMES or FREQ=...;INTERVAL=...;BYDAY=..., None when it is neither. start: the time it rings at
    first, on the clocks of its zone (a ZoneInfo): it gives the time of day, and what the words leave open."""
    m = PARTS.fullmatch(NAMES.get(asked.strip().lower(), asked.strip()))
    if not m:
        return None
    parts = dict(p.split("=") for p in m[2].upper().split(";")[1:])
    freq, every, days = m[1].upper(), parts.get("INTERVAL", "1"), parts.get("BYDAY", "")
    if freq == "WEEKLY":
        days = days or repeat.DAYS[start.weekday()]
    return repeat.parse(f"FREQ={freq};INTERVAL={every}" + f";BYDAY={days}" * bool(days)
                        + f";DTSTART={start:%Y%m%dT%H%M}00;TZID={start.tzinfo.key}")
