"""app/merge.py: the cases it shares with the web app, and random edits where nothing typed may be lost or doubled."""
import json
import pathlib
import random
import re

import pytest

from app.merge import line_ops, merge3

CASES = json.loads((pathlib.Path(__file__).parent / "merge_cases.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_cases(case):
    assert merge3(case["base"], case["mine"], case["theirs"]) == case["merged"]


def test_ticking_different_items_never_doubles_one():
    rnd = random.Random(3)
    for _ in range(1000):
        who = [rnd.choice("mt-") for _ in range(rnd.randint(3, 15))]
        items = [f"- [ ] item {i}" for i in range(len(who))]

        def ticked(by):
            return "\n".join(x.replace("[ ]", "[x]") if w in by else x for x, w in zip(items, who))
        assert merge3(ticked(""), ticked("m"), ticked("t")) == ticked("mt")


def _edited(rnd, lines, tag, word):
    """lines with one to four random edits, and the words these typed that are still there."""
    lines, typed = [list(x) for x in lines], []
    for _ in range(rnd.randint(1, 4)):
        kind = rnd.random()
        if kind < 0.35 or not lines:
            new = [tag + word() for _ in range(rnd.randint(1, 3))]
            lines.insert(rnd.randint(0, len(lines)), new)
            typed += new
        elif kind < 0.75:
            line = rnd.choice(lines)
            typed.append(tag + word())
            line.insert(rnd.randint(0, len(line)), typed[-1])
        elif kind < 0.9:
            line = rnd.choice(lines)
            if line:
                line.pop(rnd.randrange(len(line)))
        else:
            lines.pop(rnd.randrange(len(lines)))
    return "\n".join(map(" ".join, lines)), [w for w in typed if any(w in x for x in lines)]


def test_random_edits_lose_and_double_nothing():
    rnd, n = random.Random(7), iter(range(10 ** 9))

    def word():
        return str(next(n))
    for _ in range(3000):
        base = [["b" + word() for _ in range(rnd.randint(0, 6))] for _ in range(rnd.randint(0, 7))]
        (mine, a), (theirs, b) = _edited(rnd, base, "m", word), _edited(rnd, base, "t", word)
        merged = merge3("\n".join(map(" ".join, base)), mine, theirs)
        words = re.findall(r"\w+", merged)
        assert all(words.count(w) == 1 for w in a + b), (base, mine, theirs, merged)


def test_long_notes_merge_quickly(monkeypatch):
    """Thousands of lines with blank ones between used to take seconds, twice."""
    from difflib import SequenceMatcher

    from app import merge
    monkeypatch.setattr(merge, "MAX_PAIRS", 100_000)  # the same rule on a note small enough for a test
    seen = []

    class Spy(SequenceMatcher):
        def __init__(self, *a, autojunk=True):
            seen.append(autojunk)
            super().__init__(*a, autojunk=autojunk)
    monkeypatch.setattr(merge, "SequenceMatcher", Spy)
    base = [f"line {i}" if i % 2 else "" for i in range(1500)]
    mine, theirs = list(base), list(base)
    mine[1], mine[1401], theirs[31], theirs[1451] = "m1", "m2", "t1", "t2"
    want = [m if m != b else t for b, m, t in zip(base, mine, theirs)]
    assert merge3(*map("\n".join, (base, mine, theirs))) == "\n".join(want)
    assert seen and all(seen)


def test_line_ops_rebuild_the_text():
    rnd, n = random.Random(5), iter(range(10 ** 9))
    for _ in range(300):
        base = [[str(next(n)) for _ in range(rnd.randint(0, 4))] for _ in range(rnd.randint(0, 6))]
        old = "\n".join(map(" ".join, base))
        new, _ = _edited(rnd, base, "x", lambda: str(next(n)))
        text = old
        for start, end, ins in line_ops(old, new):
            text = text[:start] + ins + text[end:]
        assert text == new
