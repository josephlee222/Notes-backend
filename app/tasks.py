"""Tasks: every checklist item ("- [ ] ...") in the user's notes, the same rules as the web app's Tasks page
(Notes-frontend src/tasks.js), so the AI tools, the cards and the app agree on what a task is and when it's due.

A due date lives in the item itself as "📅 2026-12-12" (also read: "due:2026-12-12"). Dates are plain local days
(no time zone): "today" is whatever day it is for the person, which the caller passes in.
"""
import re
from datetime import date, timedelta

from .extensions import db
from .models import Note, prefetch_notes

# Items may sit inside a quote ("> - [ ] ..."), which the web editor also ticks.
TASK = re.compile(r"^(\s*(?:>\s*)*)([-*+]|\d+[.)])\s+\[( |x|X)\](\s+|$)(.*)$")
FENCE = re.compile(r"^\s*(?:>\s*)*(```|~~~)")
# The edges are spelled out because \b is another thing here than in the web app: to Python に is a letter, and a date
# with に right after it wouldn't count. (re.ASCII would lose the full-width space in "📅　2026-12-12".)
DUE = re.compile(r"(?:📅\s*|(?<![A-Za-z0-9_])due:\s*)([0-9]{4}-[0-9]{2}-[0-9]{2})(?![A-Za-z0-9_])")
MARKS = re.compile(r"[*_~`]{1,3}\Z")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# The note quick add writes to. The web app makes it with its title in the person's language (tasksNote in the
# frontend's src/i18n/languages.js), so any of these is that note.
TASKS_NOTE_TITLES = ("Tasks", "タスク", "任务", "任務")
TASKS_NOTE_TITLE = TASKS_NOTE_TITLES[0]
MAX_TEXT = 500

GROUPS = (("overdue", "Overdue"), ("today", "Today"), ("tomorrow", "Tomorrow"), ("week", "Next 7 days"),
          ("later", "Later"), ("none", "No date"))


def parse_due(text):
    """(due "YYYY-MM-DD" or None, the text without the date). The first date in the text is the one that counts."""
    m = DUE.search(text)
    if not m:
        return None, text.strip()
    before, after = text[:m.start()], text[m.end():]
    marks = MARKS.search(before)  # (of a date in bold no marks stay behind)
    if marks and after.startswith(marks[0]):
        before, after = before[:marks.start()], after[len(marks[0]):]
    # (the spaces before it aren't in the pattern: looking for them in a long run of spaces takes minutes)
    return m.group(1), (before.rstrip() + after).strip()


def put_due(text, due):
    """The text of a task with another due date, where its date stands or else at the end; None takes the date out."""
    was, rest = parse_due(text)
    if was and due:
        return DUE.sub(f"📅 {due}", text, count=1)
    return f"{rest} 📅 {due}".strip() if due else rest


def valid_day(value):
    if not value or not DAY.match(value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def task_lines(content):
    """Line numbers of checklist items outside code blocks."""
    out, fence = [], False
    for i, raw in enumerate(content.split("\n")):
        if FENCE.match(raw):
            fence = not fence
            continue
        if not fence and TASK.match(raw):
            out.append(i)
    return out


def tasks_in(content):
    """[{line, raw, indent, done, text, due, parent_text}] for one note, like the web app's tasksIn()."""
    out, stack, fence, quote = [], [], False, False
    for line, raw in enumerate((content or "").split("\n")):
        if FENCE.match(raw):
            fence = not fence
            continue
        if fence:
            continue
        if quote != raw.startswith(">"):
            stack.clear()  # a quote starts or ends
        quote = raw.startswith(">")
        m = TASK.match(raw)
        if not m:
            if raw.strip() and not raw[:1].isspace():
                stack.clear()  # a heading or paragraph ends the list
            continue
        due, text = parse_due(m.group(5))
        indent = len(m.group(1).replace("\t", "  "))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1] if stack else None
        stack.append((indent, text))
        if not text and not due:
            continue
        out.append({"line": line, "raw": raw, "indent": indent, "done": m.group(3) != " ", "text": text,
                    "due": due, "parent_text": parent[1] if parent else None})
    return out


def counts(content):
    """{done, total} checklist items in a note, or None when it has none."""
    if "[" not in (content or ""):
        return None
    lines = content.split("\n")
    marks = [TASK.match(lines[i]).group(3) for i in task_lines(content)]
    return {"done": sum(m != " " for m in marks), "total": len(marks)} if marks else None


def group(due, today):
    """Which Tasks page group a due date falls in, seen from today (both "YYYY-MM-DD")."""
    if not due:
        return "none"
    if due < today:
        return "overdue"
    if due == today:
        return "today"
    t = date.fromisoformat(today)
    if due == (t + timedelta(days=1)).isoformat():
        return "tomorrow"
    if due <= (t + timedelta(days=7)).isoformat():
        return "week"
    return "later"


# ---- changing one item -----------------------------------------------------------
# The note may have changed since the item was shown: the same line is used if it still reads the same, otherwise
# the nearest identical item; None when there is none, so a stale card never edits the wrong line.

def _locate(lines, line, expected):
    tasks = task_lines("\n".join(lines))
    if 0 <= line < len(lines) and line in tasks and lines[line] == expected:
        return line
    same = [i for i in tasks if lines[i] == expected]
    return min(same, key=lambda i: abs(i - line)) if same else None


def _edit(content, line, expected, fn):
    lines = content.split("\n")
    at = _locate(lines, line, expected)
    if at is None:
        return None
    m = TASK.match(lines[at])
    lines[at] = fn(m)
    return "\n".join(lines), at, lines[at], m.group(5)


def toggle(content, line, expected, checked):
    """(new content, line, new raw line, item text) with the item ticked or unticked, or None."""
    return _edit(content, line, expected,
                 lambda m: f"{m.group(1)}{m.group(2)} [{'x' if checked else ' '}]{m.group(4)}{m.group(5)}")


def set_due(content, line, expected, due):
    """(new content, line, new raw line, item text) with the item's due date set (or cleared with None)."""
    return _edit(content, line, expected,
                 lambda m: f"{m.group(1)}{m.group(2)} [{m.group(3)}] {put_due(m.group(5), due)}")


def find_item(content, line, text):
    """The items (as in tasks_in) that text can mean: one when it's clear, several when the caller has to ask. text is
    the item as list_tasks shows it, or its whole line in the note; line is where it was then, or None."""
    m = TASK.match(text)
    due, want = parse_due(m.group(5) if m else text)
    same = [t for t in tasks_in(content) if t["text"] == want]
    # With the tick and date that text gives, if any.
    exact = [t for t in same if due in (None, t["due"]) and (not m or t["done"] == (m.group(3) != " "))]
    here = [t for t in same if t["line"] == line]
    if here and (here[0] in exact or not exact):
        return here
    # Another item fits text better than the one on line: either that one was changed since, or it slid there.
    return same if here else exact or same


def item_line(text, due=None):
    text = " ".join((text or "").split())[:MAX_TEXT]
    return f"- [ ] {text}{f' 📅 {due}' if due else ''}"


def append_item(content, text, due=None):
    """content with a new item at the end, and the item's line number."""
    body = (content or "").rstrip()
    lines = (body.split("\n") if body else []) + [item_line(text, due)]
    return "\n".join(lines) + "\n", len(lines) - 1


# ---- across notes ------------------------------------------------------------------

def notes_with_tasks(query):
    """Narrow a notes query to ones that can hold a checklist item (cheap LIKE before parsing)."""
    return query.filter(db.or_(Note.content.like("%[ ]%"), Note.content.like("%[x]%"), Note.content.like("%[X]%")))


def tasks_note(user):
    """The user's own "Tasks" note, where quick add puts new items (None until there is one)."""
    from .services.notes import is_locked
    titles = [t.lower() for t in TASKS_NOTE_TITLES]
    rows = Note.query.filter(Note.user_id == user.id, Note.deleted_at.is_(None), Note.archived.is_(False),
                             Note.is_template.is_(False), db.func.lower(db.func.trim(Note.title)).in_(titles)
                             ).order_by(Note.edited_at.desc()).all()
    # "Tasks" first, whatever was edited last: another title may just be a note of that name.
    rows.sort(key=lambda n: titles.index(n.title.strip().lower()))
    return next((n for n in rows if not is_locked(n)), None)


def collect(user, within_labels=None, label=None):
    """[(note, item)] for every checklist item in notes the user can open (own and shared), skipping the trash,
    templates, locked notes and what this person archived, like the web app's Tasks page. Newest notes first."""
    from .notes import mine_col, with_personal
    from .services import notes as svc
    q = svc.accessible_query(user).filter(Note.deleted_at.is_(None), Note.is_template.is_(False),
                                          Note.locked.is_(False), Note.encrypted.is_(None))
    q = with_personal(q, user).filter(db.not_(mine_col(user, "archived")))
    out = []
    for n in prefetch_notes(notes_with_tasks(q).order_by(Note.edited_at.desc()).all(), user):
        if not svc.in_labels(n, within_labels, user) or (label and not svc.in_labels(n, [label], user)):
            continue
        out.extend((n, t) for t in tasks_in(n.content))
    return out
