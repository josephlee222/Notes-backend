"""Markdown as plain text, the way it reads on the page: for notifications, public pages, link previews, the cards of
custom modules and the cards AI apps show.

The web app has the same (Notes-frontend src/markdown/plain.js). Both run the cases in tests/plain_cases.json: change
them together.

A line is read once from left to right (TOKENS), as Markdown is: what comes first counts, so a * in code or after a
backslash is only a star. Every pattern has an end or stops at the next sign of its kind: a note made of thousands of
"[" can't keep the server busy.
"""
import re
import unicodedata
from html.entities import html5

from .. import tasks

_AUDIO = re.compile(r"\.(webm|ogg|oga|mp3|m4a|wav|aac|opus)(\?|#|$)", re.I)
_ADDRESS = r"[^()\n]*(?:\([^()\n]*\)[^()\n]*)*"  # may have brackets in it: .../Mercury_(planet)
_PICTURE = r"!\[(?:\\.|[^\[\]\\]|\[[^\[\]]{0,300}\]){0,500}\]"
TOKENS = re.compile("|".join((
    r"\\(?:(?P<escaped>[!-/:-@\[-`{-~])|\Z)",  # (one at the very end is a line break)
    r"(?P<ticks>`{1,3})(?!`)(?P<code>[\s\S]{0,1000}?[^`])(?P=ticks)(?!`)",
    # Maths, by the web app's rule (remarkMath.js): $5 and $12 are prices.
    r"\$\$(?P<formula>[^$]{1,1000})\$\$|\$(?P<maths>[^\s$]|[^\s$][^$]{0,1000}[^\s$])\$(?![0-9$])",
    rf"(?P<picture>{_PICTURE})\((?P<src>{_ADDRESS})\)",
    r"\[\[(?P<note>[^\[\]\n|]{1,300})(?:\|(?P<shown>[^\[\]\n]{1,300}))?\]\]",
    rf"\[(?P<link>(?:\\.|[^\[\]\\]|{_PICTURE}\({_ADDRESS}\)){{0,500}})\]\({_ADDRESS}\)",
    r"<(?P<web>[a-z][a-z0-9+.\-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>@]+)>|(?P<typed>https?://[^\s<>*~`\[\]\\]*[a-z0-9/=])",
    r"(?P<br><br\s*/?>)|(?P<html></?[a-z][^<>]*>|<!--(?:(?!<!--)[\s\S]){0,1000}?-->)",
    r"&(?:\#x(?P<hex>[0-9a-f]{1,6})|\#(?P<dec>[0-9]{1,7})|(?P<name>[a-z][a-z0-9]{1,31}));",
    r"(?P<marks>\*+|_+|~+)|`+|\$+",
)), re.I)
_SIGNS = re.compile(r"[\\`*_~$<&\[]|\s\s")  # a line with none of them is plain already


def letter(code):
    return chr(code) if code and code < 0x110000 and not 0xD800 <= code <= 0xDFFF else "\ufffd"


def read(m):
    """What people see of something TOKENS found."""
    kind = m.lastgroup
    if kind == "code" and re.fullmatch(r"(?s) .* ", m["code"]):
        return m["code"][1:-1]
    if kind == "src":
        return "🎤 Voice note " if _AUDIO.search(m["src"]) else ""
    if kind == "link":
        return plain_line(m["link"])
    if kind == "br":
        return " "
    if kind == "html" or (kind is None and m[0][0] == "\\"):
        return ""
    if kind in ("hex", "dec"):
        return letter(int(m[kind], 16 if kind == "hex" else 10))
    if kind == "name":
        return html5.get(f"{m['name']};", m[0])
    return m[0] if kind is None else m[kind]


def plain_line(line):
    """One line (or the text of one heading, item, cell...) without its marks, links, escapes and codes."""
    if not _SIGNS.search(line):
        return line.strip()
    out, runs, last, size = [], [], 0, 0  # runs: the *, _ and ~ that may be marks
    for m in TOKENS.finditer(line):
        text = read(m)
        out += (line[last:m.start()], text)
        size += m.start() - last
        if m["marks"]:
            runs.append(Run(line, m.start(), m.end(), size))
        size += len(text)
        last = m.end()
    text = "".join(out) + line[last:]
    return " ".join((_without_marks(text, runs) if runs else text).split())


_LINKED = re.compile(rf"({_PICTURE})\(({_ADDRESS})\)|(\[(?:\\.|[^\[\]\\]){{0,500}}\])\({_ADDRESS}\)")


def without_addresses(line):
    """A line of Markdown with links that lead nowhere and without its pictures. (Recordings stay: cards name them.)"""
    return _LINKED.sub(lambda m: f"{m[3]}()" if m[3] else m[0] if _AUDIO.search(m[2]) else "", line)


# ---- which of them are marks -------------------------------------------------
# CommonMark's rules, with the ones for Chinese and Japanese the web app uses (remark-cjk-friendly): a mark opens
# before a word and closes after one, also right next to 、 or 」 when there are such characters around it.
_LOOK_BACK = 20  # opening marks to try for a closing one


_WIDE = re.compile("[\u1100-\u11ff\u2e80-\u303e\u3041-\ua4c6\ua960-\ua97c\uac00-\ud7a3\uf900-\ufaff\ufe10-\ufe19"
                   "\ufe30-\ufe6b\uff01-\uffee\U00016fe0-\U0001b2fb\U00020000-\U0003fffd]")


def beside(char):
    """What stands next to a mark: (a wide character, a space or sign, one that isn't wide, a sign that isn't wide)."""
    if not char or char.isspace():
        return False, True, True, False
    wide, sign = bool(_WIDE.match(char)), unicodedata.category(char)[0] in "PS"
    return wide, sign, sign and not wide, sign and not wide


class Run:
    """The *, _ or ~ from start to end in the line. at: where they are in the plain text; left: how many still are."""
    __slots__ = ("at", "size", "left", "sign", "opens", "closes")

    def __init__(self, line, start, end, at):
        before, after = line[start - 1:start], line[end:end + 1]
        b_wide, b_any, b_edge, b_hard = beside(before)
        a_wide, a_any, a_edge, a_hard = beside(after)
        self.at, self.sign, self.size = at, line[start], end - start
        self.left = self.size
        marks = self.sign != "~"  # (bold and italics open and close next to a ~, whatever is on the other side)
        opens = not a_edge or (a_hard and (b_edge or b_wide)) or (marks and after == "~")
        closes = not b_edge or (b_hard and (a_edge or a_wide)) or (marks and before == "~")
        in_word = self.sign == "_"  # where _ is only a sign
        self.opens = opens and (not in_word or b_any or not closes)
        self.closes = closes and (not in_word or a_any or not opens)


def pairs(runs):
    """What opens and what closes, as (opening run, closing run, signs): 1 for italics, 2 for bold, 3 for both."""
    waiting = {"*": [], "_": [], "~": []}
    for r in runs:
        opened = waiting[r.sign]
        if r.closes:
            for i in range(len(opened) - 1, max(-1, len(opened) - 1 - _LOOK_BACK), -1):
                if not r.left:
                    break
                o = opened[i]
                if (o.size != r.size or r.size > 2) if r.sign == "~" else (
                        (o.closes or r.opens) and r.size % 3 and (o.size + r.size) % 3 == 0):
                    continue
                signs = min(o.left, r.left)
                o.left -= signs
                r.left -= signs
                del opened[i + 1 if o.left else i:]
                for inside in waiting.values():  # **a _b** c_ has no italics: they would end outside of the bold text
                    while inside and inside[-1].at > o.at:
                        inside.pop()
                yield o, r, signs
        if r.left and r.opens:
            opened.append(r)


def _without_marks(text, runs):
    for _ in pairs(runs):
        pass
    out, last = [], 0
    for r in runs:
        if r.left == r.size and 1 < r.size < 4 and r.opens != r.closes:
            r.left = 0  # bold that goes on in the next line has only one end here
        out += (text[last:r.at], r.sign * r.left)
        last = r.at + r.size
    return "".join(out) + text[last:]


# ---- whole notes -------------------------------------------------------------

_QUOTE = re.compile(r"\s*(?:>\s?)*")
_START = re.compile(r"\s*(?:#{1,6}\s+|(?:[-*+]|(\d+[.)]))\s+)?")
_ACROSS = re.compile(r"([*_])(?:\s*\1){2,}")
_BAR = re.compile(r"(?<!\\)\|")
_LONG = 5000  # letters of a line that count: nothing shows more of one


# Settings at the top of a note (front matter: lines like "title: x" between two lines of three dashes) aren't its text.
# The same rule as the web app's (src/markdown/frontMatter.js). A line may fit only one of the kinds: with two ways to
# read each, forty lines would take for ever.
_SETTING = r"(?:[^\s#:\]}-](?:[^\r\n:]|:(?![ \t\r\n]))*:(?=[ \t\r\n])[^\r\n]*|- [^\r\n]*|[ \t]+\S[^\r\n]*|#[^\r\n]*|[\]}][^\r\n]*)\r?\n"
_FRONT = re.compile(rf"---[ \t]*\r?\n(?=[^\s#:-])(?:{_SETTING})+---[ \t]*(?=\r?\n|\Z)")


def without_front_matter(content):
    front = content.startswith("---") and _FRONT.match(content)
    return content[front.end():] if front else content


def _is_line(line):
    """A line across the page, a table's divider, the fence of a formula."""
    return line == "$$" or ("-" in line and not line.strip("-|: \t")) or bool(_ACROSS.fullmatch(line))


def plain_lines(content, todo=True, tables=True, numbers=False):
    """The lines of a note that say something, one after another, as plain text without pictures, code blocks and the due
    dates of checklist items. todo: those items too; numbers: numbered ones keep theirs."""
    fenced = False
    for line in without_front_matter(content or "").split("\n"):
        if tasks.FENCE.match(line):
            fenced = not fenced
            continue
        if len(line) > _LONG:
            line = without_addresses(line)[:_LONG]
        line = "" if fenced else line[_QUOTE.match(line).end():].strip()
        if not line or _is_line(line) or (line[0] == "|" and not tables):
            continue
        task, start = tasks.TASK.match(line), _START.match(line)
        if task:
            text = plain_line(tasks.parse_due(task[5])[1]) if todo else ""
        else:
            text = plain_line(_BAR.sub(" ", line) if line[0] == "|" else line[start.end():])
        if text:
            yield f"{start[1]} {text}" if numbers and start[1] else text


def plain_snippet(content, size=180, between=" · ", **kinds):
    """The start of a note as plain text: size characters at most, and a … when there is more. kinds: see plain_lines."""
    out, length = [], 0
    for line in plain_lines(content, **kinds):
        out.append(line)
        length += len(line) + 1
        if length > size + 1:
            break
    text = between.join(out)
    return text[:size] + ("…" if len(text) > size else "")
