"""Per-user label preferences that follow the user across devices: pinned labels, label colours and the
label sort order. Colours also show on the user's public notebooks."""
import json

from flask import Blueprint, jsonify, request

from .extensions import db
from .utils import APIError, login_required

bp = Blueprint("label_prefs", __name__, url_prefix="/api")

COLORS = ("red", "orange", "amber", "green", "teal", "blue", "purple", "pink", "grey")
SORTS = ("az", "used", "recent")
MAX_ENTRIES = 500
MAX_LABEL = 255  # a full nested path


def empty():
    return {"pinned": [], "colors": {}, "sort": "az"}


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


def clean(data):
    """Validate a whole preferences object (PUT replaces it). Raises APIError."""
    if not isinstance(data, dict):
        raise APIError("Send a JSON object with pinned, colors and sort")
    pinned = data.get("pinned", [])
    colors = data.get("colors", {})
    sort = data.get("sort", "az")
    if not isinstance(pinned, list) or not all(isinstance(p, str) for p in pinned):
        raise APIError("pinned must be a list of label names")
    if not isinstance(colors, dict) or not all(isinstance(v, str) for v in colors.values()):
        raise APIError("colors must map label names to colour names")
    if sort not in SORTS:
        raise APIError("sort must be one of: " + ", ".join(SORTS))
    out_pins, seen = [], set()
    for p in pinned:
        p = p.strip()[:MAX_LABEL]
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out_pins.append(p)
    out_colors = {}
    for k, v in colors.items():
        k = k.strip().lower()[:MAX_LABEL]
        if not k:
            continue
        if v not in COLORS:
            raise APIError(f"Unknown colour {v!r}; use one of: " + ", ".join(COLORS))
        out_colors[k] = v
    if len(out_pins) + len(out_colors) > MAX_ENTRIES:
        raise APIError(f"At most {MAX_ENTRIES} pinned labels and colours in all")
    return {"pinned": out_pins, "colors": out_colors, "sort": sort}


def _moved(path, old, new):
    """path with the label old (or a parent of it) renamed to new, or None if it isn't under old."""
    lo = old.lower()
    if path.lower() == lo:
        return new
    if path.lower().startswith(lo + "/"):
        return new + path[len(old):]
    return None


def rename_in_prefs(user, old, new):
    """Move pins and colours along when a label (and its nested labels) is renamed. Caller commits."""
    if not user.label_prefs:
        return
    prefs = get_prefs(user)
    pins, seen = [], set()
    for p in prefs["pinned"]:
        p = _moved(p, old, new) or p
        if p.lower() not in seen:
            seen.add(p.lower())
            pins.append(p)
    colors = {}
    for k, v in prefs["colors"].items():
        moved = _moved(k, old, new)
        if moved is not None:
            colors[moved.lower()] = v
        else:
            colors.setdefault(k, v)
    prefs["pinned"], prefs["colors"] = pins, colors
    _save(user, prefs)


def colors_under(user, label):
    """Colours for label and the labels nested under it, keyed by lowercased full path."""
    lo = label.lower()
    return {k: v for k, v in get_prefs(user)["colors"].items() if k == lo or k.startswith(lo + "/")}


@bp.get("/me/label-prefs")
@login_required
def read(user):
    return jsonify(get_prefs(user))


@bp.put("/me/label-prefs")
@login_required
def replace(user):
    prefs = clean(request.get_json(silent=True))
    _save(user, prefs)
    db.session.commit()
    return jsonify(prefs)
