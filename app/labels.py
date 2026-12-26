"""What a label is, everywhere on the server: a path ("Work/Clients") that stands for itself and for every label nested
under it. Upper and lower case never matter, in any language."""
import functools
import json

from sqlalchemy import Boolean, func

MAX_LABEL = 255  # with everything it is nested under


def under(path, label):
    """Whether path is label or nested under it."""
    path, label = path.lower(), label.strip().lower()
    return path == label or path.startswith(label + "/")


def has_label(tags, label):
    return any(under(t, label) for t in tags)


def moved(path, old, new):
    """Where path is once old is called new: "Work/Clients" becomes "Job/Clients" with "Work" and "Job". A label that
    isn't under old stays what it is."""
    if not under(path, old):
        return path
    # By its parts, not its length: a letter can be longer in lower case (İ).
    return "/".join([new, *path.split("/")[old.count("/") + 1:]])


def renamed(path, old, new):
    """moved(), refusing a result that is longer than a label can be: cut short, two of them could become one."""
    path = moved(path, old, new)
    if len(path) > MAX_LABEL:
        from .utils import APIError
        raise APIError(f"That name is too long for the labels nested under it (at most {MAX_LABEL} characters with "
                       "everything above them)")
    return path


def read(stored):
    """The labels in a column of them, as models.tags_text wrote them."""
    try:
        tags = json.loads(stored)
    except (TypeError, ValueError):  # None: not a note of theirs
        return []
    return tags if isinstance(tags, list) else []


@functools.lru_cache(5000)  # many notes have the same few labels
def stored_has_label(stored, label, nested):
    """has_label() for SQL: has_label(tags, label, nested). nested false: label itself, nothing under it."""
    if nested:
        return has_label(read(stored), label)
    return label.strip().lower() in (t.lower() for t in read(stored))


def labelled(col, label, nested=True):
    """SQL: a column of labels has label or (unless nested=False) one nested under it."""
    return func.has_label(col, label, nested, type_=Boolean)
