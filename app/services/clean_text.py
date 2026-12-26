"""Clean-up of what the web app's editor wrote into notes until December 2026.

Where Markdown couldn't say it otherwise (a space at the edge of bold text or at the end of a line, italics inside a
word), it wrote characters as codes: **Agenda:&#x20;**&#x62;udget for **Agenda:** budget. The page looks right, but
nobody can read, search or find such text. It writes none any more; clean() takes the old ones out.

A note must read the same afterwards. So only codes in the editor's own shape, at the places where it put them, are
touched, never code, formulas, addresses or HTML. Each change is read again with the rules the web app reads by, and
when anything but a space at the edge of a line would be different, the codes stay. tests/clean_cases.json has what the
old editor made of some hundred texts; the web app's tests hold the same file against its real reader.
"""
import re

from .plain import TOKENS, Run, beside, letter, pairs, read, without_front_matter

CODE = re.compile(r"&#x([0-9A-F]{1,6});")  # (people write &#x5fc5; or &#24517;, too: those stay)
_STRAY = re.compile(r"^[ >]*\\\r?$", re.M)  # a line break at the end of a paragraph: a \ on a line of its own
_EFFORT = 1_000_000  # letters to read again in one note, at most, to find out which codes can go when not all can
_DEEPEST = 100  # quotes and lists in each other


def codes_in(content):
    """How many the note has: codes in the editor's shape, and lines with nothing but a backslash."""
    return len(CODE.findall(content or "")) + len(_STRAY.findall(content or ""))


def clean(content):
    """The text of a note without the editor's codes: the same text when it has none, or none that surely can go."""
    new, effort = content, [_EFFORT]
    for _ in range(5):  # (where a line break was a code, there is a new line to look at)
        before = new
        new = _once(new, effort) if codes_in(new) else new
        if new == before:
            break
    # Whatever may be wrong in here: every letter is still there, or the note stays as it was.
    return new if new == content or _letters(new) == _letters(content) else content


def _letters(content):
    return re.sub(r"[\s*_~\\>]+", "", _decoded(content))


def _decoded(text):
    return CODE.sub(lambda m: letter(int(m[1], 16)), text)


def _once(content, effort):
    """effort: how much of it is left, for all lines together (it goes down)."""
    # A line keeps its own end: a note from Windows has \n only where the editor wrote a paragraph or a list again.
    if re.search(r"\r(?!\n)", content):
        return content  # (as on the first Macs)
    lines = content.split("\n")
    ends = ["\r\n" if line.endswith("\r") else "\n" for line in lines]
    lines = [line.rstrip("\r") for line in lines]
    for kind, places in _blocks(lines):
        if kind == "text":
            _clean_paragraph(lines, places, ends, effort)
        else:
            [(i, at)] = places
            lines[i] = lines[i][:at] + (_clean_row if kind == "row" else _clean_heading)(lines[i][at:], effort)
    *kept, (last, _) = [(line, end) for line, end in zip(lines, ends) if line is not None]
    return "".join(line + end for line, end in kept) + last


def _blank(text):
    """(To Markdown, the wide space of Japanese text is a letter.)"""
    return not text.strip(" \t\r")


# ---- where the text is -------------------------------------------------------
# Read line by line the way Markdown does, with lists and quotes in each other.

_ITEM = re.compile(r"(?:[-*+]|(\d{1,9})[.)])(?=[ \t\r]|$)")
_BOX = re.compile(r"\[[ xX]\] +(?=[^ \r])")
_FENCE = re.compile(r"(`{3,}(?=[^`]*$)|~{3,}|\${2,}(?=[^$]*$))")
_HEADING = re.compile(r"#{1,6}(?:[ \t]+|\r?$)")
_ACROSS = re.compile(r"([-*_=])(?: *\1)*[ \r]*$")  # a line across the page, or what makes a heading of the text above it
_HTML = re.compile(r"<(?:/?[a-z][a-z0-9-]*(?=[\s/>]|$)|[!?])", re.I)
_LONG_HTML = {"<pre": "</pre>", "<script": "</script>", "<style": "</style>", "<textarea": "</textarea>", "<!--": "-->", "<?": "?>", "<![cdata[": "]]>"}
_NAMED = re.compile(r"\[[^\]]+\]:")  # [1]: https://... and footnotes
_DIVIDER = re.compile(r"[ >]*+\|? *+:?-++:? *+(?:\| *+:?-++:? *+)*+\|?[ \r]*$")  # under the names of a table's columns


def _signs(line, items, text_at):
    """The quote and list signs a line starts with: where in it they end, how many quotes deep it is, the list items it is
    in as (quotes around it, the column its text starts at), how many of those go on from the line before and whether one
    starts here, and whether the rest is code. text_at: where the paragraph is that the line may belong to."""
    at = deep = base = 0
    new = False
    items = list(items)
    held = len(items)
    checked = -1
    while True:
        begin = at + len(line[at:]) - len(line[at:].lstrip(" \t"))
        column = len(line[:begin].expandtabs(4))
        if _blank(line[begin:]):
            items = [x for x in items if x[0] <= deep]
            return begin, deep, items, min(held, len(items)), new, False
        if checked < deep:
            checked = deep
            kept = next((k for k, (q, c) in enumerate(items) if q == deep and c > column), len(items))
            del items[kept:]
            held = min(held, kept)
            base = max([base] + [c for q, c in items if q == deep])
        item = _ITEM.match(line, begin)
        if column - base >= 4 or deep + len(items) > _DEEPEST:
            break
        if line[begin] == ">":
            at = begin + 2 if line[begin + 1:begin + 2] == " " else begin + 1
            base = len(line[:at].expandtabs(4))
            deep += 1
        elif item and not _ACROSS.match(line, begin):
            after = line[item.end():]
            if text_at == (deep, items) and (item[1] not in (None, "1") or _blank(after)):
                break  # (in the middle of a paragraph that is only text)
            at = item.end()
            end = len(line[:at].expandtabs(4))
            base = len(line[:len(line) - len(after.lstrip(" \t"))].expandtabs(4))
            if _blank(after) or base - end > 4:
                base = end + 1
            items = [x for x in items if x[0] <= deep]
            held = min(held, len(items))
            items.append((deep, base))
            new, checked = True, deep
        else:
            break
    items = [x for x in items if x[0] <= deep]
    return begin, deep, items, min(held, len(items)), new, column - base >= 4


def _blocks(lines):
    """The text in a note: ("text", [(line, where in it the text starts), ...]) for a paragraph, and ("heading", [...])
    or ("row", [...]) for a heading and a table's row. Without code, formulas, HTML and settings at the top."""
    out, items = [], []
    text = place = None  # the paragraph that may go on, and where it is: (quotes around it, list items)
    closing = None  # what ends the code, formula or HTML the line is in ("": an empty line), and the quotes around that
    table = False
    whole = "\n".join(lines)
    settings = whole[:len(whole) - len(without_front_matter(whole))]
    for i in range(settings.count("\n") + 1 if settings else 0, len(lines)):
        line = lines[i]
        at, deep, now, held, new, code = _signs(line, items, place if text else None)
        rest = line[at:]
        if closing:
            sign, quotes, is_html = closing
            if deep >= quotes and held == len(items):
                if is_html and sign:
                    closing = ("" if sign in rest.lower() else sign, quotes, True)
                elif deep == quotes and not code and rest.startswith(sign) and not rest.strip().strip(sign[:1]):
                    closing = None
                continue
            closing = None
        if _blank(rest):
            text, table, items = None, False, now
            continue
        fence, heading = _FENCE.match(rest), _HEADING.match(rest)
        other = fence or heading or _ACROSS.match(rest) or _HTML.match(rest) or _NAMED.match(rest)
        around = [x for x in place[1] if x[0] < deep] if text else []  # (without the list a quote was in, it is another one)
        if text and not new and deep <= place[0] and around == [x for x in now if x[0] < deep] and (code or not other):
            if (deep, now) != place:  # not indented as far as the text above it: the app shows that as a line of its own
                text = []
                out.append(("text", text))
            text.append((i, at))
            continue
        text, items = None, now
        table = table and not (new or other)
        if code:
            continue
        if fence:
            closing = (fence[1], deep, False)
        elif heading:
            out.append(("heading", [(i, at + heading.end())]))
        elif _HTML.match(rest):
            low = rest.lower()
            end = next((v for k, v in _LONG_HTML.items() if low.startswith(k)), "")
            closing = ("" if end in low[4:] else end, deep, True)
        elif other:
            continue
        elif table or ("|" in rest and i + 1 < len(lines) and "|" in lines[i + 1] and _DIVIDER.match(lines[i + 1])):
            table = True
            out.append(("row", [(i, at)]))
        else:
            box = _BOX.match(rest) if new else None
            text, place = [(i, at + (box.end() if box else 0))], (deep, now)
            out.append(("text", text))
    return out


# ---- a paragraph, a heading, a row -------------------------------------------

_LAST_BREAK = re.compile(r"(?<=[^\\\s])(?:[ \t]*&#xA;){1,99}$")


def _clean_paragraph(lines, places, ends, effort):
    first, start = places[0]
    before, after = lines[first - 1] if first else "", lines[places[-1][0] + 1:]
    alone = not after or _blank(after[0])
    then = after[0].lstrip() if after else ""
    over = alone or (then[:1] not in "<[" and _BLOCK.match(then))  # (a line that begins with <b> or [x] goes on with it)
    text = "\n".join(lines[i][at:] for i, at in places)
    shorter = _LAST_BREAK.sub("", text)
    if over and not _BLOCK.match(shorter.rpartition("\n")[2]):
        text = shorter
    texts = _clean_inline(text, effort, "indent").split("\n")
    # What had only a space on it is an empty line, and those are written as a \ (nothing at all would be the end of the
    # paragraph). At the end of the paragraph nobody sees one: there it goes.
    said = max((k for k, text in enumerate(texts) if text.strip(" \\")), default=-1)
    if said < 0:
        # It goes when it stands alone: not in a list or quote, and not between two lists, which would be one without it.
        then = next((x for x in after if not _blank(x)), "")
        if not (alone and _blank(lines[first][:start]) and before is not None and _blank(before)) or then[:1] in (" ", "\t") or _ITEM.match(then):
            return
    for k, (i, at) in enumerate(places):
        if k <= said:
            indent = re.sub(r"[^>\s]", " ", lines[i][:at])
            lines[i] = lines[i][:at] + (texts[k] or ("\\" if lines[i][at:] else "")).replace(_BREAK, ends[i] + indent)
        elif over:
            lines[i] = None if k else ""


def _clean_heading(text, effort):
    new = _clean_inline(text, effort)
    return text if new.endswith("#") else new  # (which wouldn't be shown)


def _clean_row(row, effort):
    cells = re.split(r"(?<!\\)(\|)", row)
    for k, cell in enumerate(cells):
        text = cell.strip(" \t\r")
        if text:
            cells[k] = cell.replace(text, _clean_inline(text, effort), 1)
    return "".join(cells)


# ---- in the text -------------------------------------------------------------
# A text is taken apart into [kind, source, more] with kind one of: "space" and "letter" (more: the character, if it is
# written as a code), "open" and "close" (a mark; more: the number of its pair), "line" (the end of one), "link" (more:
# its text) and "text" (more: what is read, None for code, formulas and other things that are taken as they are).

_BREAK = "\v"  # stands for a line break that was a code: a paragraph's lines are counted as long as it is worked on
_WORDS = re.compile(r"\n|[^\S\n]+|\S+")
_ADDRESS = re.compile(r"(?:https?://|www\.|[\w.+-]+@)[\w.-]*", re.I)
_WHOLE_ADDRESS = re.compile(r"(?:https?\\?://|www\\?\.)[^ \t\n*_~]*", re.I)  # (the app makes a link of https\://... too)
_BLOCK = re.compile(r"#{1,6}(?:\s|$)|(?:[-*+]|\d{1,9}[.)])(?:\s|$)|[>|]|`{3}|~{3}|\$\$|</?[a-z!?]|\[[^\]]*\]:|[-*_=][-*_= ]*$", re.I)


def _is_sign(char):
    """Whether the old editor took it for a sign or a space. (An emoji was a letter to it.)"""
    return beside(char)[1] and char <= "\uffff"


def _parts(text):
    out, runs, last = [], [], 0

    def words(s):
        out.extend(["line" if w == "\n" else "space" if w.isspace() else "text", w, None if w.isspace() else w] for w in _WORDS.findall(s))

    for m in TOKENS.finditer(text):
        words(text[last:m.start()])
        last, src = m.end(), m[0]
        if m["marks"]:
            runs.append((len(out), Run(text, m.start(), m.end(), len(out))))
            out.append(None)
        elif CODE.fullmatch(src):
            char = letter(int(m["hex"], 16))
            out.append(["letter" if char == "\n" or not _is_sign(char) else "space" if char.isspace() else "text", src, char])
        elif m["link"] is not None:
            out.append(["link", src, m["link"]])
        else:
            out.append(["text", src, read(m) if m.lastgroup in ("escaped", "hex", "dec", "name") else src if src[0] in "`$" and not src.strip("`$") else None])
    words(text[last:])
    starts, ends = {}, {}
    for number, (opened, closed, size) in enumerate(pairs([run for _, run in runs])):
        starts.setdefault(opened.at, []).insert(0, ["open", opened.sign * size, number])
        ends.setdefault(closed.at, []).append(["close", closed.sign * size, number])
    for at, run in reversed(runs):
        rest = run.sign * run.left
        out[at:at + 1] = ends.get(at, []) + ([["text", rest, rest]] if rest else []) + starts.get(at, [])
    return out


def _reading(parts):
    """What people see: [text, marks] in order, without spaces at the edges of lines."""
    out, on = [["", None]], {}
    gap = False

    def add(text, marks):
        nonlocal gap
        if gap and out[-1][0][-1:] not in ("", "\n") and text != "\n":
            out.append([" ", None])
        gap = False
        if out[-1][1] == marks:
            out[-1][0] += text
        else:
            out.append([text, marks])

    for kind, src, more in parts:
        if kind == "open":
            on[more] = src[0] if src[0] == "~" else len(src)
            continue
        if kind == "close":
            del on[more]
            continue
        if kind in ("space", "line") or more == "\n":
            for char in more or src:
                if char in " \t":
                    gap = True
                else:
                    add(char, None)
            continue
        marks = ("~" in on.values(), any(n in (1, 3) for n in on.values()), any(n != "~" and n > 1 for n in on.values()))
        if kind == "link":
            add("\0[", marks)
            out += [[text, inner and tuple(map(max, inner, marks))] for text, inner in _reading(_parts(more))]
            add("\0" + src[len(more) + 1:], marks)
        else:
            add("\0" + src if more is None else more, marks)
    return [x for x in out if x[0]]


def _addresses(text):
    """The web addresses in it, as far as they go: a wide space right after one becomes a part of it."""
    return _ADDRESS.findall(text), _WHOLE_ADDRESS.findall(_decoded(text))


def _same(old, new):
    """Whether two texts read the same, and no line starts something else than before."""
    if _reading(_parts(old)) != _reading(_parts(new.replace(_BREAK, "\n"))) or _addresses(old) != _addresses(new):
        return False
    for before, after in zip(old.split("\n"), new.split("\n")):
        after, *more = after.split(_BREAK)
        if (_BLOCK.match(after) and not _BLOCK.match(before)) or (more and _blank(after)) or any(_blank(x) or _BLOCK.match(x) for x in more):
            return False
    return True


def _clean_inline(text, effort, edges="none"):
    """The text of a paragraph, heading, cell or link. edges: what a space at the start or end of a line is there: "none"
    at all, an "indent" when there are several at the start, or "some", like any other."""
    if not CODE.search(text) or _BREAK in text:
        return text
    parts = _parts(text)
    for part in parts:
        if part[0] == "link" and CODE.search(part[2]):
            part[1:] = ["[" + (inner := _clean_inline(part[2], effort, "some")) + part[1][len(part[2]) + 1:], inner]
    # Line by line, except where a mark goes on in the next one.
    out, here, on = [], [], 0
    for part in parts + [["line", "", None]]:
        on += (part[0] == "open") - (part[0] == "close")
        if part[0] == "line" and not on:
            out += (_clean_line(here, edges, effort), part[1])
            here = []
        else:
            here.append(part)
    return "".join(out) + "".join(p[1] for p in here)


def _clean_line(parts, edges, effort):
    old = "".join(p[1] for p in parts)
    todo = _editors(parts, edges)
    if not todo or "<!--" in old or any(kind == "text" and more and src[0] == "`" for kind, src, more in parts):
        return old  # (a ` without another one: this may be code that began in another line)

    best, done, turned, tries = old, set(), set(), max(2, effort[0] // len(old))

    def attempt(codes, stars):
        nonlocal best, done, turned, tries
        tries -= 1
        effort[0] -= len(old)
        new = _without(parts, done | codes, turned | stars, edges)
        if not _same(old, new):
            return False
        best, done, turned = new, done | codes, turned | stars
        return True

    # All at once, else each half of them, and so on.
    waiting = [_groups(parts, todo)]
    while waiting and tries > 0:
        groups = waiting.pop()
        codes, low = (set().union(*sets) for sets in zip(*groups))
        if attempt(codes, set()) or (low and attempt(codes, low)):
            continue
        if len(groups) > 1:
            half = len(groups) // 2
            waiting += [groups[half:], groups[:half]]
        elif len(codes) > 1:
            waiting += [[({k}, set())] for k in codes]
    return best


def _editors(parts, edges):
    """Which parts are codes at a place where the editor wrote them."""
    marks = ("open", "close")
    found = set()

    def side(k, step):
        """What a mark would see there: "" for a letter, " " for a space, "." for a sign."""
        if not 0 <= k < len(parts) or parts[k][0] == "line":
            return " "
        kind, src, more = parts[k]
        if kind in ("letter", "space"):
            return " " if kind == "space" else ""
        return "." if kind in ("link", *marks) or more is None or _is_sign(more[0 if step > 0 else -1]) else ""

    k = 0
    while k < len(parts):
        kind, src, more = parts[k]
        start = k
        k += 1
        if kind == "space":  # (several in a row are one)
            while k < len(parts) and parts[k][0] == "space":
                k += 1
        codes = [i for i in range(start, k) if parts[i][2]]
        if kind not in ("space", "letter") or not codes or (more == "\n" and edges != "indent"):
            continue
        for near, step in ((k, 1), (start - 1, -1)):
            if not 0 <= near < len(parts) or parts[near][0] == "line":
                if kind == "space" and edges != "some":
                    found.update(codes)
            elif parts[near][0] == marks[step < 0]:  # outside of a mark
                within = side(near + step, step)
                if within == " " or (kind == "letter" and (within == "." or parts[near][1][0] == "_")):
                    found.update(codes)
            elif parts[near][0] in marks:
                far = near + step
                while 0 <= far < len(parts) and parts[far][0] in marks:
                    far += step
                if kind == "space" or (parts[near][1][0] == "_" and side(far, step) == ""):
                    found.update(codes)
    return found


def _groups(parts, todo):
    """Codes that have to go together, as (which, their pairs of _): those around marks that touch, or around the same."""
    groups, of = {}, {}  # a group's number -> its codes and pairs; a pair -> its group's number
    codes, numbers = set(), set()
    for k, (kind, src, more) in enumerate(parts + [["text", "", ""]]):
        if k in todo:
            codes.add(k)
        if kind in ("open", "close"):
            numbers.add(more)
        elif kind not in ("space", "letter") and (codes or numbers):
            ours = sorted({of[n] for n in numbers if n in of}, key=lambda g: len(groups[g][1])) or [k]
            group = groups.setdefault(ours[-1], (set(), set()))
            for others in [(codes, numbers)] + [groups.pop(g) for g in ours[:-1]]:
                group[0].update(others[0])
                group[1].update(others[1])
                of.update(dict.fromkeys(others[1], ours[-1]))
            codes, numbers = set(), set()
    low = {more for kind, src, more in parts if kind == "open" and src[0] == "_"}
    return [(codes, numbers & low) for codes, numbers in groups.values() if codes]


def _without(parts, some, stars, edges):
    """The text with these codes as the characters they stand for, spaces outside of marks, and * for these pairs of _."""
    out = []
    for k, (kind, src, more) in enumerate(parts):
        if k in some:
            out.append(["line", _BREAK, None] if more == "\n" else ["moved" if kind == "space" else "text", more, None])
        else:
            out.append([kind, src.replace("_", "*") if kind in ("open", "close") and more in stars else src, more])
    moving = True
    while moving:
        moving, k = False, 0
        while k < len(out):
            if out[k][0] not in ("space", "moved"):
                k += 1
                continue
            end = k
            while end < len(out) and out[end][0] in ("space", "moved"):
                end += 1
            if any(x[0] == "moved" for x in out[k:end]):
                gap = ["moved", "".join(x[1] for x in out[k:end]), None]
                before, after = out[k - 1] if k else ["", "", None], out[end] if end < len(out) else ["", "", None]
                moving = moving or after[0] == "close" or before[0] == "open"
                if after[0] == "close" and before[0] == "open" and before[2] == after[2]:
                    out[k - 1:end + 1] = [gap]  # bold with nothing in it
                    k -= 1
                elif after[0] == "close":
                    out[k:end + 1] = [after, gap]
                elif before[0] == "open":
                    out[k - 1:end] = [gap, before]
                else:
                    out[k:end] = [gap]
                k += 1
            else:
                k = end
    for k, (kind, src, _) in enumerate(out):
        if kind != "moved" or edges == "some":
            continue
        if k + 1 == len(out) or out[k + 1][0] == "line":
            src = src.rstrip(" \t")
        if src and (not k or out[k - 1][0] == "line"):
            rest = src.lstrip(" \t")
            indent = src[:len(src) - len(rest)]
            src = f"&#x{ord(indent[0]):X};{src[1:]}" if edges == "indent" and indent not in ("", " ") else rest
        out[k][1] = src
    return "".join(x[1] for x in out)
