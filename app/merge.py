"""Three-way text merge for notes, line by line, that never drops either side's text.

merge3(base, mine, theirs): `mine` and `theirs` both started from `base`. Changes that touch different
lines are all kept. Where both changed the same lines, mine is kept and theirs' new lines are added after
it, so nothing typed is lost (a deletion that clashes with an edit is skipped).
"""
from difflib import SequenceMatcher


def _lines(s):
    return (s or "").splitlines(keepends=True)


def _region(a, b):
    n = min(len(a), len(b))
    p = 0
    while p < n and a[p] == b[p]:
        p += 1
    s = 0
    while s < n - p and a[len(a) - 1 - s] == b[len(b) - 1 - s]:
        s += 1
    return p, len(a) - s, b[p:len(b) - s]


def _char_merge(base, mine, theirs):
    """Each side changed one stretch of text: if the stretches don't touch, apply both exactly."""
    m0, m1, _ = _region(base, mine)
    t0, t1, ins = _region(base, theirs)
    delta = len(mine) - len(base)
    if t1 < m0 or (t1 == m0 and t0 < t1):
        return mine[:t0] + ins + mine[t1:]
    if t0 > m1 or (t0 == m1 and m0 < m1):
        return mine[:t0 + delta] + ins + mine[t1 + delta:]
    return None


def merge3(base, mine, theirs):
    base, mine, theirs = base or "", mine or "", theirs or ""
    if theirs == base or mine == theirs:
        return mine
    if mine == base:
        return theirs
    simple = _char_merge(base, mine, theirs)
    if simple is not None:
        return simple
    # Compare whole lines: make sure every text ends with a newline, and put it back as it was after.
    nl = lambda x: x if x.endswith("\n") else x + "\n"
    strip_end = not mine.endswith("\n") and not theirs.endswith("\n")
    b, m, t = _lines(nl(base)), _lines(nl(mine)), _lines(nl(theirs))

    bmap = {}
    touched = [False] * (len(b) + 1)  # base positions mine changed (including insertion points)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, b, m, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                bmap[i1 + k] = j1 + k
        else:
            for k in range(i1, i2 + 1):
                touched[k] = True

    def at(i):
        """Position in mine of base line i (or the end)."""
        while i < len(b) and i not in bmap:
            i += 1
        return bmap[i] if i < len(b) else len(m)

    edits = []  # (start, end, lines) in mine's line positions
    mine_set = set(m)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, b, t, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        new = t[j1:j2]
        if not any(touched[k] for k in range(i1, i2 + 1)) and (i1 == i2 or all(k in bmap for k in range(i1, i2))):
            start = at(i1)
            end = bmap[i2 - 1] + 1 if i2 > i1 else start
            edits.append((start, end, new))
        else:
            # Both sides changed this part: keep mine, and add theirs' lines that mine doesn't have.
            extra = [ln for ln in new if ln not in mine_set]
            if extra:
                pos = at(i2)
                edits.append((pos, pos, extra))
    out = list(m)
    for start, end, new in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        out[start:end] = new
    merged = "".join(out)
    if strip_end and merged.endswith("\n"):
        merged = merged[:-1]
    return merged


def line_ops(old, new):
    """Edits that turn old into new as [(start, end, text)] character offsets, last first, so they can be
    applied one after another without shifting the ones still to come."""
    if old == new:
        return []
    a, b = _lines(old), _lines(new)
    offs = [0]
    for ln in a:
        offs.append(offs[-1] + len(ln))
    ops = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old_part, new_part = "".join(a[i1:i2]), "".join(b[j1:j2])
        # Trim to the characters that actually differ inside the changed lines.
        p = 0
        while p < min(len(old_part), len(new_part)) and old_part[p] == new_part[p]:
            p += 1
        s = 0
        while s < min(len(old_part), len(new_part)) - p and old_part[len(old_part) - 1 - s] == new_part[len(new_part) - 1 - s]:
            s += 1
        ops.append((offs[i1] + p, offs[i2] - s, new_part[p:len(new_part) - s]))
    return sorted(ops, key=lambda o: o[0], reverse=True)
