"""Asking an admin to install a module. Someone who is no admin offers a zip (permission packages, rpc.py) and sends it here
with a few words; it waits in MODULES_DIR/_asked/ until an admin installs or declines it, in Admin › Features.

A request ("ask") is a row of module_asks, one per person and module. Asking again puts a new row with a new id in the place
of the old one, so an admin can't install something else than what they looked at: the id they have is gone then (404, code
gone). Its zip is deleted once it is decided or taken back. Decided ones stay for KEEP_DAYS, for the person to read.

The apps get the person's own ones with /api/auth/me (`asked`), and admins how many wait (`asks_waiting`). In every answer
`id` is the module's id and `ask` the request's own.
"""
import hashlib
import io
import json
import os
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy.orm import joinedload, undefer

from ...extensions import db
from ...models import ModuleAsk, User, iso, new_id, utcnow
from ...utils import admin_required, login_required, text_field, write_upload
from .errors import RpcError

bp = Blueprint("module_asks", __name__, url_prefix="/api")

MAX_WORDS = 300
KEEP_DAYS = 90
# How many of their requests the apps get with /api/auth/me: the newest.
MAX_LISTED = 20


# ---- The zips that wait -----------------------------------------------------------------------------------------------

def folder():
    return os.path.join(current_app.config["MODULES_DIR"], "_asked")  # no module's id starts with _


def zip_path(ask_id):
    return os.path.join(folder(), f"{ask_id}.zip")


def drop_zips(ask_ids):
    for ask_id in ask_ids:
        _remove(zip_path(ask_id))


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def waiting_ids(**which):
    return [i for (i,) in db.session.query(ModuleAsk.id).filter_by(state="waiting", **which)]


def waiting_bytes():
    return db.session.query(db.func.sum(ModuleAsk.size)).filter_by(state="waiting").scalar() or 0


def zip_of(ask_id):
    """(the request, its zip), when it still waits."""
    row = _waiting(ask_id)
    try:
        with open(zip_path(row.id), "rb") as f:
            return row, f.read()
    except FileNotFoundError:
        raise RpcError(f"Its file is gone. {_name(row.user)} can ask again.", 410, code="no_file") from None


def tidy(now):
    """Once an hour: old requests that were decided, and files of none that waits (the server stopped half-way)."""
    from . import by_age

    ModuleAsk.query.filter(ModuleAsk.decided_at < now - timedelta(days=KEEP_DAYS)).delete()
    old = [path for age, path in by_age(folder()) if age > 3600]
    for path in set(old).difference(map(zip_path, waiting_ids())) if old else ():
        _remove(path)


# ---- As the apps see them ---------------------------------------------------------------------------------------------

def _name(user):
    return user.display_name or user.username


def view(row):
    return {"ask": row.id, "id": row.module_id, **json.loads(row.names_json), "version": row.version, "state": row.state,
            "answer": row.answer, "asked_at": iso(row.asked_at), "decided_at": iso(row.decided_at),
            "seen": row.seen_at is not None}


def _of(user_id, **which):
    return ModuleAsk.query.filter_by(user_id=user_id, **which).order_by(ModuleAsk.asked_at.desc(), ModuleAsk.id)


def of_person(user_id):
    """The person's own requests, newest first."""
    return [view(r) for r in _of(user_id).limit(MAX_LISTED)]


def for_module(user_id, module_id):
    """What the person asked for of this module, or None."""
    row = _of(user_id, module_id=module_id).first()
    return view(row) if row else None


def in_me(user):
    """What /api/auth/me says about requests: nothing at all for most people."""
    mine = of_person(user.id)
    waiting = ModuleAsk.query.filter_by(state="waiting").count() if user.is_admin else 0
    return {**({"asked": mine} if mine else {}), **({"asks_waiting": waiting} if waiting else {})}


def for_admins():
    """The ones that wait, oldest first: what is in the zip, as look_at() said then, and how that compares with what runs
    now. file: whether the zip is there, which it isn't after restoring a backup without it."""
    from . import active_packages, against

    active = active_packages()
    rows = (ModuleAsk.query.filter_by(state="waiting").options(undefer(ModuleAsk.about_json), joinedload(ModuleAsk.user))
            .order_by(ModuleAsk.asked_at, ModuleAsk.id))
    out = []
    for r in rows:
        about = json.loads(r.about_json)
        out.append({**about, **against(about, active.get(r.module_id)), "ask": r.id, "via": r.via, "words": r.words,
                    "by": {"id": r.user_id, "name": _name(r.user)}, "asked_at": iso(r.asked_at),
                    "file": os.path.isfile(zip_path(r.id))})
    return out


# ---- Asking -----------------------------------------------------------------------------------------------------------

def add(user, via, data, words, builtin_ids):
    """Ask for the module in this zip, which the module `via` offered. What the person asked for of the same module before
    makes way. PackageError says what is wrong with the zip."""
    from . import _one_at_a_time, active_packages, against, look_at

    words = words.replace("\r\n", "\n").strip()  # (a form sends every new line as two characters)
    if len(words) > MAX_WORDS:
        raise RpcError(f"\"words\" can be up to {MAX_WORDS} characters")
    about = look_at(data, builtin_ids)
    del about["code"], about["installed"]  # (worked out again each time)
    row = ModuleAsk(id=new_id(), user_id=user.id, via=via, module_id=about["id"], version=about["version"],
                    names_json=json.dumps({k: about[k] for k in ("name", "name_localized") if k in about}),
                    sha256=hashlib.sha256(data).hexdigest(), size=len(data), words=words, about_json=json.dumps(about))
    with _one_at_a_time():
        # (Only now: an admin may have installed it a moment ago, and then nobody would answer this one.)
        runs = against(about, active_packages().get(row.module_id))
        if runs["code"]:
            raise RpcError(f"{runs['installed']['name']} is already installed", 409, code=runs["code"])
        others = ModuleAsk.query.filter(db.or_(ModuleAsk.user_id != row.user_id, ModuleAsk.module_id != row.module_id),
                                        ModuleAsk.state == "waiting")
        limits, count_and_size = current_app.config, (db.func.count(), db.func.coalesce(db.func.sum(ModuleAsk.size), 0))
        count, size = others.filter_by(user_id=row.user_id).with_entities(*count_and_size).one()
        if count >= limits["MODULE_ASKS_PER_PERSON"] or count and size + row.size > limits["MODULE_ASKED_MB_PER_PERSON"] * 2**20:
            raise RpcError("Too many requests. Take one back first.", 409, code="too_many_asked")
        if others.with_entities(*count_and_size).one()[1] + row.size > limits["MODULE_ASKED_MB"] * 2**20:
            raise RpcError("No room for more requests. Tell an admin.", 409, code="asked_full")
        os.makedirs(folder(), exist_ok=True)
        write_upload(io.BytesIO(data), zip_path(row.id))
        try:
            before = waiting_ids(user_id=row.user_id, module_id=row.module_id)
            ModuleAsk.query.filter_by(user_id=row.user_id, module_id=row.module_id).delete()
            db.session.add(row)
            db.session.flush()
            asked = view(row)  # (once it is saved, the next request may take its place)
            db.session.commit()
        except BaseException:
            drop_zips([row.id])
            raise
        drop_zips(before)
    return asked


def m_asked(user, p, ctx):
    """packages.asked: what the person asked for through this module, and how it stands."""
    asked = [{k: v for k, v in view(r).items() if k != "ask"} for r in _of(user.id, via=ctx["module_id"])]
    ctx["count"] = len(asked)
    return {"asked": asked}


METHODS = {"packages.asked": (m_asked, "packages", "read")}


@bp.delete("/module-asks/<ask_id>")
@login_required
def take_back(user, ask_id):
    """Take back one that waits, or take a decided one off the list."""
    if not ModuleAsk.query.filter_by(id=ask_id, user_id=user.id).delete():
        raise _gone()
    db.session.commit()
    drop_zips([ask_id])
    return jsonify({"asked": of_person(user.id)})


@bp.post("/module-asks/seen")
@login_required
def seen(user):
    """The person was told how these requests were decided: {"asks": [their ids]}. Another may have been meanwhile."""
    asks = (request.get_json(silent=True) or {}).get("asks")
    if not isinstance(asks, list):
        raise RpcError("Send {\"asks\": [...]}")
    ModuleAsk.query.filter(ModuleAsk.user_id == user.id, ModuleAsk.id.in_([str(i) for i in asks[:MAX_LISTED]]),
                           ModuleAsk.state != "waiting", ModuleAsk.seen_at.is_(None)).update({"seen_at": utcnow()})
    db.session.commit()
    return jsonify({"asked": of_person(user.id)})


# ---- Deciding --------------------------------------------------------------------------------------------------------

def _gone():
    return RpcError("This request has changed", 404, code="gone")


def _waiting(ask_id):
    row = ModuleAsk.query.filter_by(id=ask_id, state="waiting").first()
    if row is None:
        raise _gone()
    return row


def _decide(ask_ids, state, admin, answer=""):
    """Returns how many of these still waited. The caller commits, and deletes their zips then."""
    return ModuleAsk.query.filter(ModuleAsk.id.in_(ask_ids), ModuleAsk.state == "waiting").update(
        {"state": state, "answer": answer, "decided_at": utcnow(), "decided_by": admin.id}, synchronize_session=False)


def fulfil(module_id, sha256, admin):
    """This very zip runs now, whichever way it came in: everyone who waited for it has it (install() in __init__.py).
    Returns the ids, for their zips to go once that is saved."""
    ids = waiting_ids(module_id=module_id, sha256=sha256)
    _decide(ids, "installed", admin)
    return ids


@bp.get("/admin/module-asks")
@admin_required
def admin_list(admin):
    return jsonify({"asked": for_admins()})


@bp.post("/admin/module-asks/<ask_id>/install")
@admin_required
def admin_install(admin, ask_id):
    """Install what was asked for: {"sure": true} after a question (409, as for POST /api/admin/modules/packages),
    {"on": true} to switch it on for the person who asked."""
    from .. import ALL_MODULES, admin_summary
    from . import AskFirst, PackageError, install

    body = request.get_json(silent=True) or {}
    row, data = zip_of(ask_id)
    asker = row.user_id
    try:
        done = install(data, admin, set(ALL_MODULES), sure=body.get("sure") is True)
    except AskFirst as e:
        _waiting(ask_id)  # another admin was quicker: it is this very version that runs now
        raise RpcError(str(e), 409, **e.about) from None
    except PackageError as e:
        raise RpcError(str(e), 422, code="bad_package") from None
    if body.get("on") is True:
        _switch_on(asker, done["id"])
    return jsonify({"installed": done, "modules": admin_summary(), "asked": for_admins()}), 201


def _switch_on(user_id, module_id):
    """On for this person. A module that is off for everyone becomes one that people may turn on."""
    from .. import policies, set_choice, set_policy

    user, policy = db.session.get(User, user_id), policies().get(module_id)
    if policy == "off":
        set_policy(module_id, "available")
    if user is not None and policy not in (None, "always_on"):  # (None: another admin removed it a moment ago)
        set_choice(user, module_id, True)


@bp.post("/admin/module-asks/<ask_id>/decline")
@admin_required
def admin_decline(admin, ask_id):
    """{"answer": a word to the person, which may be left out}"""
    answer = text_field(request.get_json(silent=True) or {}, "answer", MAX_WORDS)
    if not _decide([ask_id], "declined", admin, answer):
        raise _gone()
    db.session.commit()
    drop_zips([ask_id])
    return jsonify({"asked": for_admins()})
