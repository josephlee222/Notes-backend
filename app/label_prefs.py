"""Per-user label preferences that follow the user across devices: pinned labels, label colours, the label sort order
and labels that aren't on a note yet. Colours also show on the user's public notebooks."""
import json

from flask import Blueprint, jsonify, request

from .extensions import db, write_lock
from .labels import MAX_LABEL, renamed, under
from .utils import APIError, login_required

bp = Blueprint("label_prefs", __name__, url_prefix="/api")

COLORS = ("red", "orange", "amber", "green", "teal", "blue", "purple", "pink", "grey")
SORTS = ("az", "used", "recent")
MAX_ENTRIES = 500


def empty():
    # extra: labels without a note, which would otherwise be nowhere.
    return {"pinned": [], "colors": {}, "sort": "az", "extra": []}


def get_prefs(user):
    try:
        data = json.loads(user.label_prefs) if user.label_prefs else None
    except ValueError:
        data = None
    out = empty()
    if isinstance(data, dict):
        out.update({k: data[k] for k in out if k in data})
    return out


def _save(user, prefs):
    user.label_prefs = json.dumps(prefs, separators=(",", ":"))


def _labels(value, what):
    """A list of labels, each once whatever its case."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise APIError(f"{what} must be a list of label names")
    return _once(v.strip()[:MAX_LABEL] for v in value)


def _once(labels):
    out = {}
    for label in filter(None, labels):
        out.setdefault(label.lower(), label)
    return list(out.values())


def clean(data, stored):
    """Validate a whole preferences object (PUT replaces what is stored). Raises APIError."""
    if not isinstance(data, dict):
        raise APIError("Send a JSON object with pinned, colors, sort and extra")
    pinned = _labels(data.get("pinned", []), "pinned")
    colors = data.get("colors", {})
    sort = data.get("sort", "az")
    if not isinstance(colors, dict) or not all(isinstance(v, str) for v in colors.values()):
        raise APIError("colors must map label names to colour names")
    if sort not in SORTS:
        raise APIError("sort must be one of: " + ", ".join(SORTS))
    out_colors = {}
    for k, v in colors.items():
        k = k.strip().lower()[:MAX_LABEL]
        if not k:
            continue
        if v not in COLORS:
            raise APIError(f"Unknown colour {v!r}; use one of: " + ", ".join(COLORS))
        out_colors[k] = v
    if len(pinned) + len(out_colors) > MAX_ENTRIES:
        raise APIError(f"At most {MAX_ENTRIES} pinned labels and colours in all")
    # A web app from before Dec 2026 keeps these on the device and doesn't send them.
    extra = _labels(data["extra"], "extra") if "extra" in data else stored["extra"]
    if len(extra) > MAX_ENTRIES:
        raise APIError(f"At most {MAX_ENTRIES} labels without a note")
    return {"pinned": pinned, "colors": out_colors, "sort": sort, "extra": extra}


def rename_in_prefs(user, old, new):
    """Move pins, colours and labels without a note along when a label (and its nested labels) is renamed. Caller
    commits."""
    if not user.label_prefs:
        return
    prefs = get_prefs(user)
    for key in ("pinned", "extra"):
        prefs[key] = _once(renamed(label, old, new) for label in prefs[key])
    # The colour of the renamed label wins over the one the new name had.
    colors = sorted(prefs["colors"].items(), key=lambda c: under(c[0], old))
    prefs["colors"] = {renamed(label, old, new).lower(): color for label, color in colors}
    _save(user, prefs)


def remove_from_prefs(user, gone):
    """Forget the pins, colours and labels without a note that gone(label) says were deleted. Caller commits."""
    if not user.label_prefs:
        return
    prefs = get_prefs(user)
    for key in ("pinned", "extra"):
        prefs[key] = [label for label in prefs[key] if not gone(label)]
    prefs["colors"] = {label: color for label, color in prefs["colors"].items() if not gone(label)}
    _save(user, prefs)


def colors_under(user, label):
    """Colours for label and the labels nested under it, keyed by lowercased full path."""
    return {k: v for k, v in get_prefs(user)["colors"].items() if under(k, label)}


@bp.get("/me/label-prefs")
@login_required
def read(user):
    prefs = get_prefs(user)
    # A web app from before Dec 2026 sends everything it was given back with its next change, however old, and would take
    # away what other devices added to `extra` since. It isn't told of it: one that knows it asks for it.
    if "extra" not in request.args:
        del prefs["extra"]
    return jsonify(prefs)


@bp.put("/me/label-prefs")
@login_required
def replace(user):
    data = request.get_json(silent=True)
    write_lock(user)
    prefs = clean(data, get_prefs(user))
    _save(user, prefs)
    db.session.commit()
    return jsonify(prefs)
