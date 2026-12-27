"""Three-way text merge for notes, line by line, that never drops either side's text.

merge3(base, mine, theirs): `mine` and `theirs` both started from `base`. Changes to different lines, or to
different words of one line, are all kept. Where both changed the same words, mine is kept and theirs' lines are
added after it, so nothing typed is lost (a deletion that clashes with an edit is skipped).

The web app has the same merge (Notes-frontend src/merge.js) for changes that meet on the device. Both run the
cases in tests/merge_cases.json: change them together.
"""
import re
from collections import Counter
from difflib import SequenceMatcher

# A line's words. The box of a checklist item is one of them; Chinese and Japanese count character by character.
WORDS = re.compile(r"\[[ xX]\]|[\u2e80-\U0010ffff]|[^\W\u2e80-\U0010ffff]+|\s+|[^\w\s]")
BOX = re.compile(r"\[[ xX]\]")
# Comparing takes a step for every pair of equal lines. Past this many pairs (about half a second) the lines that
# repeat a lot, such as blank ones, are left out of lining the texts up.
MAX_PAIRS = 8_000_000


def _lines(s):
    return re.findall(r"[^\n]*\n|[^\n]+", s or "")


def _ends(a, b):
    """How many items a and b share at the start, and at the end after that."""
    n = min(len(a), len(b))
    p = 0
    while p < n and a[p] == b[p]:
        p += 1
    s = 0
    while s < n - p and a[len(a) - 1 - s] == b[len(b) - 1 - s]:
        s += 1
    return p, s


def _changes(a, b):
    """What turns a into b: [(start, end, new items)] in a's positions, in order."""
    p, s = _ends(a, b)
    a, b = a[p:len(a) - s], b[p:len(b) - s]
    if not a or not b:
        return [(p, p + len(a), b)] if a or b else []
    seen = Counter(b) if len(a) * len(b) > MAX_PAIRS else {}
    many = sum(seen.get(x, 0) for x in a) > MAX_PAIRS
    ops = SequenceMatcher(None, a, b, autojunk=many).get_opcodes()
    return [(p + i1, p + i2, b[j1:j2]) for tag, i1, i2, j1, j2 in ops if tag != "equal"]


def _alike(x, y):
    """Is y the line x, edited?"""
    x, y = BOX.sub("", x).strip(), BOX.sub("", y).strip()
    return x == y or 2 * sum(_ends(x, y)) >= max(len(x), len(y))


def _finer(lines, changes):
    """Changed stretches cut into single lines where the new line is an edit of the old one, so that two people
    ticking neighbouring items don't meet."""
    for start, end, new in changes:
        i, j = 0, len(new)
        after = []
        while start < end and i < j and _alike(lines[start], new[i]):
            yield start, start + 1, new[i:i + 1]
            start, i = start + 1, i + 1
        while start < end and i < j and _alike(lines[end - 1], new[j - 1]):
            after.append((end - 1, end, new[j - 1:j]))
            end, j = end - 1, j - 1
        if start < end or i < j:
            yield start, end, new[i:j]
        yield from reversed(after)


def _holds(a, b):
    """Everything in b is also in a, in order (or was typed further there)."""
    i = 0
    for x in a:
        if i < len(b) and (x == b[i] or (b[i] != "\n" and x.startswith(b[i].rstrip("\n")))):
            i += 1
    return i == len(b)


def _both(m, t):
    """The new lines of both sides, for one place."""
    if _holds(m, t):
        return m
    if _holds(t, m):
        return t
    p, s = _ends(m, t)
    # Blank lines set paragraphs apart: each side keeps its own next to what it wrote.
    while p and not m[p - 1].strip():
        p -= 1
    while s and not m[len(m) - s].strip():
        s -= 1
    return m[:len(m) - s] + t[p:]


def _weave(base, mine, theirs, clash, touch=False):
    """base with both lists of changes made. Where two meet (or, with touch, stand next to each other), `clash`
    says what goes there: it gets the piece of base when both changed exactly that, else None, and the new items
    of each side. None from it gives up."""
    todo = sorted([(s, e, 0, new) for s, e, new in mine] + [(s, e, 1, new) for s, e, new in theirs],
                  key=lambda c: c[:3])
    out, pos, i = [], 0, 0
    while i < len(todo):
        first, start, end = i, *todo[i][:2]
        new, sides = ([], []), set()
        while i < len(todo):
            s, e, side, items = todo[i]
            # Changes meet when they share an item or the same gap between two.
            if sides and not (s < end or (s == end and (touch or s == e == start))):
                break
            new[side].extend(items)
            sides.add(side)
            end = max(end, e)
            i += 1
        put = new[0] or new[1]
        if len(sides) == 2:
            same = all(c[:2] == (start, end) for c in todo[first:i])
            put = clash(base[start:end] if same else None, *new)
            if put is None:
                return None
        out += base[pos:start] + put
        pos = end
    return out + base[pos:]


def _words_meet(old, m, t):
    if old is None:
        return None
    return m if _holds(m, t) else t if _holds(t, m) else None


def _lines_meet(old, m, t):
    if old and len(old) == len(m) == len(t) == 1 and not (_holds(m, t) or _holds(t, m)):
        line = _line(old[0], m[0], t[0])
        if line is None:
            line = _typed_on(old[0], m[0], t[0])
        if line is not None:
            return [line]
    return _both(m, t)


def _typed_on(base, m, t):
    """The line of the side that is further, when both put something in at the same place and one of the two is how the other
    begins: the same typing, seen earlier and later. (Right before a word it is one word with that, which _line can't tell
    apart: "very ni" and "very" in front of "cold" make "very nicold" and "verycold".)"""
    (p, s), (q, r) = _ends(base, m), _ends(base, t)
    if p != q or s != r or p + s < len(base):
        return None
    a, b = m[p:len(m) - s], t[p:len(t) - s]
    return m if a.startswith(b) else t if b.startswith(a) else None


def _line(base, m, t):
    """One line both sides changed: their changes together, or None when they touch."""
    b, m, t = WORDS.findall(base), WORDS.findall(m), WORDS.findall(t)
    cm, ct = _changes(b, m), _changes(b, t)
    # Too little left of the line on either side: the mix would read as neither.
    count = lambda items: sum(not w.isspace() for w in items)
    if any(2 * sum(count(b[s:e]) for s, e, _ in c) > count(b) for c in (cm, ct)):
        return None
    out = _weave(b, cm, ct, _words_meet, touch=True)
    return None if out is None else "".join(out)


def _one_place(base, mine, theirs):
    """Each side changed one stretch of text and they don't touch: both exactly as typed. (Counted in letters, a new
    last line seems to begin inside the line above it when both end alike: next to added or removed lines, a whole line
    has to lie in between.)"""
    (mp, ms), (tp, ts) = _ends(base, mine), _ends(base, theirs)
    m1, t1 = len(base) - ms, len(base) - ts
    put, ins = mine[mp:len(mine) - ms], theirs[tp:len(theirs) - ts]
    delta = len(mine) - len(base)
    if t1 >= mp and tp <= m1:
        return None
    gap = ("\n" if min(m1, t1) == 0 else base[min(m1, t1) - 1]) + base[min(m1, t1):max(mp, tp)]
    if "\n" in base[mp:m1] + put + base[tp:t1] + ins and gap.count("\n") < 2:
        return None
    if t1 < mp:
        return mine[:tp] + ins + mine[t1:]
    return mine[:tp + delta] + ins + mine[t1 + delta:]


# The editor used to write some characters as codes, **Agenda:&#x20;**&#x62;udget for **Agenda:** budget, and takes them
# out when it writes a paragraph again; so does the clean-up of stored notes (services/clean_text.py).
CODE = re.compile(r"&#x([0-9A-F]{1,5}|10[0-9A-F]{4});")


def _bare(line):
    """The same for a line with codes and without them: the characters themselves (but a line break), spaces after the marks
    they stand at, _ as *, and no marks around nothing. All else counts: 2 * 3 isn't 23, and making a word bold is an edit."""
    def spaces_last(m):
        parts = m[0].split()
        if len(parts) == 2 and parts[0] == parts[1][::-1]:
            return " "
        return "".join(parts) + ("" if parts == [m[0]] else " ")

    line = CODE.sub(lambda m: m[0] if m[1] == "A" else chr(int(m[1], 16)), line)
    return re.sub(r"[\s*~]+", spaces_last, line.replace("_", "*")).strip()


def _without_codes(base, *texts):
    """The texts to merge (what they started from first), with the lines whose codes are gone in one of them written like
    that in all: nobody edited those, and they must not clash with a line someone did edit."""
    known = dict.fromkeys(base.split("\n"))
    written = [x for text in texts for x in text.split("\n") if x and not (x in known and CODE.search(x))]
    clean = {_bare(x): x for x in sorted(written, key=lambda x: -len(CODE.findall(x)))}  # (the one with the fewest codes)
    new = {}
    for line in known:
        if CODE.search(line):
            whole = clean.get(_bare(line))
            found = [whole] if whole else [clean.get(_bare(part)) for part in line.split("&#xA;")]  # (that was a line break)
            if all(found):
                new[line] = "\n".join(found)
    return ["\n".join(new.get(x, x) for x in text.split("\n")) for text in (base, *texts)]


def merge3(base, mine, theirs):
    base, mine, theirs = base or "", mine or "", theirs or ""
    if base not in (mine, theirs) and CODE.search(base):
        base, mine, theirs = _without_codes(base, mine, theirs)
    if theirs == base or mine == theirs:
        return mine
    if mine == base:
        return theirs
    simple = _one_place(base, mine, theirs)
    if simple is not None:
        return simple
    # Compare whole lines: make sure every text ends with a newline, and put it back as it was after.
    b, m, t = (_lines(x if not x or x.endswith("\n") else x + "\n") for x in (base, mine, theirs))
    merged = "".join(_weave(b, _finer(b, _changes(b, m)), _finer(b, _changes(b, t)), _lines_meet))
    if merged.endswith("\n") and not mine.endswith("\n") and not theirs.endswith("\n"):
        merged = merged[:-1]
    return merged


def line_ops(old, new):
    """Edits that turn old into new as [(start, end, text)] character offsets, last first, so they can be
    applied one after another without shifting the ones still to come."""
    if old == new:
        return []
    a = _lines(old)
    offs = [0]
    for ln in a:
        offs.append(offs[-1] + len(ln))
    ops = []
    for i1, i2, items in _changes(a, _lines(new)):
        # Trim to the characters that actually differ inside the changed lines.
        text = "".join(items)
        p, s = _ends(old[offs[i1]:offs[i2]], text)
        ops.append((offs[i1] + p, offs[i2] - s, text[p:len(text) - s]))
    return ops[::-1]
