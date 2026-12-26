"""Notes as plain text: what reminders, public pages, AI cards and modules show of them."""
import json
import time
from pathlib import Path

from app import push, social, tasks
from app.modules.custom import rpc
from app.services.plain import plain_line, plain_snippet, without_addresses, without_front_matter

CASES = json.loads(Path(__file__).with_name("plain_cases.json").read_text("utf-8"))


def test_reads_as_on_the_page():
    """The same cases as the web app's (src/markdown/plain.cases.json there)."""
    wrong = [(md, text, plain_line(md)) for md, text in CASES if plain_line(md) != text]
    assert not wrong and len(CASES) > 40


def test_start_of_a_note():
    assert plain_snippet("## Day 1\n- [ ] Buy [card](http://x)\n![i](http://u)\n```\ncode\n```") == "Day 1 · Buy card"
    assert plain_snippet("- [ ] Pay rent 📅 2026-07-02, then call Tom") == "Pay rent, then call Tom"
    # A table as the web app writes it: a dash per column, and <br> between the lines of a cell.
    assert plain_snippet("| Day | Plan |\n| - | :-: |\n| Mon | Run<br>Swim |\n- item") == "Day Plan · Mon Run Swim · item"
    assert plain_snippet("See [[Hotel notes]] and [[Hotel notes|our hotel]]") == "See Hotel notes and our hotel"
    assert plain_snippet("> 1. **重要：**必ず読む\n\\- $5 and $12, 3\\*4\\\n***") == "重要：必ず読む · - $5 and $12, 3*4"
    assert plain_snippet("") == plain_snippet(None) == ""
    # Settings at the top (front matter) aren't text; a rule, text and a rule are.
    assert plain_snippet("---\ntitle: Trip\ntags:\n  - a\nurl: http://x\n---\n# Day 1") == "Day 1"
    assert plain_snippet("---\nHello there\n---\nmore") == "Hello there · more"
    long = plain_snippet("word " * 100, 50)
    assert len(long) == 51 and long.endswith("…")


def test_board_cards():
    """Custom modules get the start of a note without its checklist items, and its first picture."""
    def excerpt(md):
        return plain_snippet(md, rpc.EXCERPT, " ", todo=False)

    md = "# Trip\n> See [the site](https://x.test/a_b) and [[Budget|money]]\n- [ ] Book\n* **Bold** and _it_ snake_case 2 * 3\n" \
         "```js\ncode()\n```\n![pic](https://x.test/a.png \"t\")\n---\n1. one\n| a | b |\n|---|---|"
    assert excerpt(md) == "Trip See the site and money Bold and it snake_case 2 * 3 one a b"
    assert excerpt("- [x] only\n- [ ] items") == ""
    assert excerpt("See [Mercury](https://e.com/Mercury_(planet)) tonight") == "See Mercury tonight"
    assert excerpt("![map](https://e.com/Map_(old).png) hi") == "hi"


def test_public_cards():
    assert social._preview("# Trip\n![p](/uploads/a.png)\nSee [the **site**](https://x.test/" + "a" * 900 + ") now\n- [ ] Pack") == \
        "# Trip\n\nSee [the **site**]() now\n- [ ] Pack"
    assert social._preview("![🎤 Voice](/uploads/a.webm)") == "![🎤 Voice](/uploads/a.webm)"
    long = social._preview("one two three " * 100)
    assert 590 < len(long) <= 600 and long.endswith(("one", "two", "three"))
    assert social._preview("あ" * 700) == "あ" * 600
    assert social._preview("a\n" * 20).count("\n") == 9 and social._preview(None) == ""


def test_odd_text_is_quick():
    """A note made of thousands of signs can't keep the server busy."""
    n = 100_000
    texts = [(sign * n)[:n] for sign in (
        "[", "![", "[[", "*", "_", "<", "$", "\\", "`", "~", "&", "&#", "|", ">", "- ", "(", " ", "* ", "_a", "a*", "**a", "[a](", "![a](", "$a ",
        "$$", "<a ", "<!--", "`a", "](", "https://", "**あ、")]
    texts += ["*" * n + "x", "[a](" + "(b)" * (n // 3), " " * n + "x", "a" + "*b_c~~" * (n // 6)]
    slowest = 0
    for text in texts:
        for md in (text, "- [ ] " + text, "| " + text):
            start = time.process_time()
            plain_line(md), without_addresses(md), plain_snippet(md), plain_snippet(md, 200, " ", todo=False)
            social._preview(md), push.first_words(md), tasks.counts(md)
            slowest = max(slowest, time.process_time() - start)
    assert slowest < 4  # (0.3 s here; patterns that look back take minutes)


def test_settings_without_an_end_are_quick():
    """A line that could be read in two ways, forty times, would take years."""
    start = time.process_time()
    for line in ("]b: c", "}b: c", "a: b", "- a: b", "#a: b", " a: b"):
        content = "---\na: b\n" + f"{line}\n" * 200
        assert without_front_matter(content) == content
        assert without_front_matter(content + "---\ntext") == "\ntext"
    assert time.process_time() - start < 2
