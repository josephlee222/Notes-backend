"""What the web app looks like, for the whole account (Settings > Appearance): the accent colour, a tinted or a black
background, the fonts, the line spacing. The app alone knows what the values mean, so that it can have a new font or
colour without a new server."""
import json
import re
import time

from flask import Blueprint, jsonify, request

from .extensions import db, write_lock
from .utils import APIError, login_required

bp = Blueprint("appearance", __name__, url_prefix="/api")

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")  # the name of a colour, a font...
HEX = re.compile(r"#[0-9a-fA-F]{6}")
FIELD = re.compile(r"[a-zA-Z][a-zA-Z0-9]{0,31}")
MAX_FIELDS = 24
MAX_SIZE = 1000  # characters, as JSON


def _is_slug(value):
    return isinstance(value, str) and bool(SLUG.fullmatch(value))


def _is_colour(value):
    return _is_slug(value) or isinstance(value, str) and bool(HEX.fullmatch(value))


def _is_switch(value):
    return isinstance(value, bool)


def _is_simple(value):
    # (The comparison is also false for NaN, and for what no browser reads back as it was.)
    return _is_slug(value) or isinstance(value, (bool, int, float)) and abs(value) <= 2**53


KNOWN = {"accent": (_is_colour, "a colour name or #rrggbb"), "tinted": (_is_switch, "true or false"),
         "black": (_is_switch, "true or false"), "font": (_is_slug, "the name of a font"),
         "noteFont": (_is_slug, "the name of a font"), "spacing": (_is_slug, "the name of a spacing")}
# Fields of a newer app are kept too: another device of the same person knows them.
OTHER = (_is_simple, "a short name, a number, true or false")


def of(user):
    """{"at": ms, "look": {...}}, the last change and when it was made, or None when nothing was ever chosen. look holds
    only what isn't as it is from the start."""
    try:
        kept = json.loads(user.appearance) if user.appearance else None
    except ValueError:
        return None
    fits = isinstance(kept, dict) and isinstance(kept.get("at"), int) and isinstance(kept.get("look"), dict)
    return kept if fits else None


def _check_size(look):
    if len(look) > MAX_FIELDS:
        raise APIError(f"At most {MAX_FIELDS} fields in look")
    if len(json.dumps(look)) > MAX_SIZE:
        raise APIError("look is too large")


def clean(data):
    """(at, look, changed) of a request. Raises APIError."""
    if not isinstance(data, dict) or not isinstance(data.get("look"), dict):
        raise APIError("Send a JSON object with at and look")
    at, look, changed = data.get("at"), data["look"], data.get("changed")
    if isinstance(at, bool) or not isinstance(at, int) or at < 0:
        raise APIError("at must be a time in milliseconds")
    if changed is not None and not (isinstance(changed, list) and all(isinstance(name, str) for name in changed)):
        raise APIError("changed must be a list of fields")
    _check_size(look)
    for name, value in look.items():
        if not FIELD.fullmatch(name):
            raise APIError("The fields of look must have short names")
        fits, what = KNOWN.get(name, OTHER)
        if not fits(value):
            raise APIError(f"{name} must be {what}")
    return at, look, changed


@bp.put("/me/appearance")
@login_required
def change(user):
    """The newer of two changes wins. What it isn't about (changed) stays as another device has it: this one may not have
    heard of that yet. The answer is always what is kept now."""
    at, look, changed = clean(request.get_json(silent=True))
    write_lock(user)
    kept = of(user)
    now = int(time.time() * 1000)
    # A device whose clock is ahead must not win against every later change. (One that knows what is kept says a later time
    # than that, which counts even when the server's own clock was set back since.)
    at = min(at, max(now, kept["at"] + 1) if kept else now)
    if not kept or at > kept["at"]:
        if kept and changed is not None:
            others = {k: v for k, v in kept["look"].items() if k not in changed}
            look = {**others, **{k: look[k] for k in changed if k in look}}
            _check_size(look)
        kept = {"at": at, "look": look}
        user.appearance = json.dumps(kept, separators=(",", ":"))
    db.session.commit()
    return jsonify(kept)
