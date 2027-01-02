"""Feature modules that can be switched on or off: per user, within a policy the admin sets.

The web app has a folder per module (src/modules/<id>/); this file is the server side of the same ids. A module that
is off is hidden in the apps and its API routes and MCP tools refuse, but its data is kept: turning it back on brings
everything back.

Who decides (effective()):
  admin policy "off"        -> off for everyone, the user can't turn it on
  admin policy "always_on"  -> on for everyone, the user can't turn it off
  admin policy "available"  -> the user's choice, off until they turn it on
  admin policy "default_on" -> the user's choice, on until they turn it off
and a module is off while any module it requires is off.

Modules not listed here are part of the app for everyone (more become switchable in later phases).

Migrations: a module that has tables keeps its schema changes on its own Alembic branch, labelled with its id, in
app/modules/<id>/migrations/ (see migration_dirs()). Turning a module on or off never changes the schema: every
table is always there.
"""
import os
from collections import Counter
from dataclasses import dataclass, field
from functools import wraps

from flask import Blueprint, jsonify, request

from ..extensions import db
from ..models import ModulePolicy, User, UserModule, utcnow
from ..utils import APIError, admin_required, login_required

POLICIES = ("off", "available", "default_on", "always_on")


class ModuleOff(Exception):
    """Raised by require() when a module is off for the user; the API answers 403 with code module_disabled."""

    def __init__(self, module_id, reason):
        super().__init__(f"{switchable()[module_id].name} is turned off for this account")
        self.module = module_id
        self.reason = reason


@dataclass(frozen=True)
class Module:
    id: str
    name: str
    requires: tuple = ()
    default_policy: str = "default_on"
    # MCP tools that belong to the module: hidden from the tool list and refused while it is off.
    tools: frozenset = field(default_factory=frozenset)
    # False: the feature is a module (its tools are tagged) but can't be switched off yet, so it is on for everyone
    # and isn't listed to the apps. Later phases flip these.
    switchable: bool = True
    # A custom module (app/modules/custom): installed by an admin, off until the admin picks a policy.
    custom: bool = False


def _m(id, name, *tools, **kw):
    return Module(id, name, tools=frozenset(tools), **kw)


# Every built-in module, a module before the ones that require it. Tools that belong to none are core (CORE_TOOLS).
ALL_MODULES = {m.id: m for m in (
    _m("tasks", "Tasks", "list_tasks", "update_task", "ui_set_task_due", "ui_add_task"),
    _m("calendar", "Calendar", "agenda", "ui_agenda"),
    _m("reminders", "Reminders", "list_reminders", "set_reminder", "ui_set_reminder"),
    _m("graph", "Graph", "graph_overview", "note_links"),
    _m("templates", "Templates", "list_templates"),
    _m("marketplace", "Template marketplace", "browse_marketplace", "get_marketplace_template", "install_template",
       "publish_template", requires=("templates",)),
    _m("notebooks", "Public notebooks", "list_notebooks", "publish_notebook", "update_notebook", "unpublish_notebook"),
    _m("comments", "Comments", "list_comments", "add_comment", "resolve_comment", "delete_comment"),
    _m("lock", "Locked notes"),
    # Content modules: off hides their tools in the apps and shows their content as plain text. Only uploads can be
    # refused on the server (notes are text, so a note with a diagram or a formula saves the same either way).
    _m("attachments", "File attachments"),
    _m("media", "Voice notes and drawing"),
    _m("diagrams", "Diagrams"),
    _m("math", "Maths"),
    # Live editing on a note follows its owner's switch (collaborators join the owner's session); off, people's
    # edits merge through ordinary sync instead.
    _m("live", "Live editing"),
    # AI apps (MCP): every tool needs it (the guard checks it before any module's own switch). Off until the person
    # allows AI apps, as before modules: connecting an app turns it on. The admin's "off" policy is the server-wide
    # AI switch. Interactive cards keep their own switches (app/mcp_views.py) inside it.
    _m("ai", "AI apps", default_policy="available"),
)}
# The modules people and admins can switch.
MODULES = {mid: m for mid, m in ALL_MODULES.items() if m.switchable}
TOOL_MODULE = {tool: m.id for m in MODULES.values() for tool in m.tools}
# Every model-visible MCP tool belongs to a module or to the core; tests/test_modules.py keeps this complete.
CORE_TOOLS = frozenset({
    "search_notes", "list_notes", "get_note", "get_notes", "find_note", "list_labels", "get_backlinks",
    "list_versions", "get_version", "list_trash", "create_note", "append_to_note", "replace_in_note", "update_note",
    "set_note_properties", "rename_label", "restore_version", "restore_from_trash", "trash_note", "share_note",
    "unshare_note", "update_notes_matching", "upload_image", "ui_open_note", "ui_list_notes", "ui_toggle_task",
})


def custom_modules():
    """{id: Module} for the custom modules installed now (their active versions), by name."""
    from .custom import active_packages

    return {mid: Module(mid, row.name, default_policy="off", custom=True) for mid, row in active_packages().items()}


def switchable():
    """Every module people and admins can switch: the built-in ones, then the installed custom ones."""
    return {**MODULES, **custom_modules()}


def policies(mods=None):
    """{module id: policy} for every module, the admin's choice or the module's default."""
    mods = switchable() if mods is None else mods
    rows = dict(db.session.query(ModulePolicy.module_id, ModulePolicy.policy).all())
    return {mid: rows.get(mid) if rows.get(mid) in POLICIES else m.default_policy for mid, m in mods.items()}


def choices(user_id):
    """{module id: True/False} for the modules this user switched themselves."""
    return dict(db.session.query(UserModule.module_id, UserModule.enabled).filter(UserModule.user_id == user_id).all())


def effective(user, pol=None, mine=None):
    """{module id: {"enabled", "locked", "reason"}} for one user.

    locked: the user can't change it (the admin's policy decides). reason: why it is off or locked, for the apps to
    show: "admin_off", "admin_on", "requires:<id>", or None."""
    mods = switchable()
    return _states(mods, policies(mods) if pol is None else pol, choices(user.id) if mine is None else mine)


def _states(mods, pol, mine):
    """effective(), from what was read already."""
    out = {}
    for mid, m in mods.items():  # requires come first in MODULES, so their result is known
        p = pol.get(mid, m.default_policy)
        if p == "off":
            on, locked, reason = False, True, "admin_off"
        elif p == "always_on":
            on, locked, reason = True, True, "admin_on"
        else:
            on, locked, reason = mine.get(mid, p == "default_on"), False, None
        missing = next((r for r in m.requires if not out[r]["enabled"]), None)
        if on and missing:
            on, reason = False, f"requires:{missing}"
        out[mid] = {"enabled": on, "locked": locked, "reason": reason}
    return out


def enabled(user, module_id):
    state = effective(user).get(module_id)
    return True if state is None else state["enabled"]


def enabled_by_id(user_id, module_id):
    """enabled() for one module without loading the user or every module: two primary-key reads, for hot paths
    such as live editing exchanges (about one a second per open editor)."""
    m = MODULES.get(module_id)
    if m is None:
        m = custom_modules().get(module_id)
        if m is None:
            return True
    row = db.session.get(ModulePolicy, module_id)
    p = row.policy if row is not None and row.policy in POLICIES else m.default_policy
    if p == "off":
        return False
    if p != "always_on":
        mine = db.session.get(UserModule, (user_id, module_id))
        if not (mine.enabled if mine is not None else p == "default_on"):
            return False
    return all(enabled_by_id(user_id, r) for r in m.requires)


def enabled_for_users(user_ids, module_id):
    """{user id: enabled} for many users at once (admin lists). Modules with requires aren't supported here."""
    m = MODULES[module_id]
    assert not m.requires
    p = policies()[module_id]
    if p in ("off", "always_on"):
        return {uid: p == "always_on" for uid in user_ids}
    mine = dict(db.session.query(UserModule.user_id, UserModule.enabled)
                .filter(UserModule.module_id == module_id, UserModule.user_id.in_(list(user_ids))).all())
    return {uid: bool(mine.get(uid, p == "default_on")) for uid in user_ids}


def as_list(user):
    """The modules list sent to the apps (in /api/auth/me): one entry per switchable module. A custom module's entry
    also has "custom": what the apps need to show and open it (app/modules/custom app_info), plus "granted": the
    permissions this person agreed to (the apps ask again when the active version wants more), and "saved": how many
    bytes it keeps for them."""
    from .custom import active_packages, app_info, storage

    packages = active_packages()
    allowed, saved = {}, {}
    if packages:
        from .custom.rpc import grants_for
        allowed, saved = grants_for(user.id), storage.used_by_module(user.id)
    return [{"id": mid, **state,
             **({"custom": {**app_info(packages[mid]), "granted": allowed.get(mid, []), "saved": saved.get(mid, 0)}}
                if mid in packages else {})}
            for mid, state in effective(user).items()]


def require(user, module_id):
    state = effective(user).get(module_id)
    if state is None:
        return
    if not state["enabled"]:
        raise ModuleOff(module_id, state["reason"])


def requires_module(module_id):
    """For routes taking the signed-in user first (under @login_required): refuse while the module is off."""
    def deco(fn):
        @wraps(fn)
        def wrapper(user, *args, **kwargs):
            require(user, module_id)
            return fn(user, *args, **kwargs)
        return wrapper
    return deco


def module_off_response(e):
    return jsonify({"error": str(e), "code": "module_disabled", "module": e.module, "reason": e.reason}), 403


def set_choice(user, module_id, on):
    """Record the user's own choice. Turning a module on also turns on what it requires (when the user may)."""
    pol = policies()
    state = effective(user, pol)
    if state[module_id]["locked"]:
        raise ValueError("locked")
    todo = [module_id]
    if on:
        stack = list(switchable()[module_id].requires)
        while stack:
            dep = stack.pop()
            if not state[dep]["enabled"]:
                if state[dep]["locked"]:
                    raise ValueError(f"requires:{dep}")
                todo.append(dep)
            stack.extend(MODULES[dep].requires)
    now = utcnow()
    for mid in todo:
        row = db.session.get(UserModule, (user.id, mid))
        if row is None:
            db.session.add(UserModule(user_id=user.id, module_id=mid, enabled=on, updated_at=now))
        else:
            row.enabled, row.updated_at = on, now
    db.session.commit()


def set_policy(module_id, policy):
    row = db.session.get(ModulePolicy, module_id)
    if row is None:
        db.session.add(ModulePolicy(module_id=module_id, policy=policy))
    else:
        row.policy = policy
    db.session.commit()


def admin_summary():
    """Each module with its policy and how many active users have it on."""
    from .custom import ModulePackage, active_packages, app_info, has_files, storage, webhooks

    mods = switchable()
    pol = policies(mods)
    packages = active_packages()
    kept = {mid for mid, version in db.session.query(ModulePackage.module_id, ModulePackage.version)
            .filter(ModulePackage.active.is_(False)) if has_files(mid, version)}
    names = dict(db.session.query(User.id, User.username).filter(
        User.id.in_([p.installed_by for p in packages.values() if p.installed_by])).all()) if packages else {}
    saved = storage.totals() if packages else {}
    # Counted the way each person has it, so a module that needs one they don't have on isn't counted as on.
    chosen = {uid: {} for (uid,) in db.session.query(User.id).filter(User.is_active.is_(True))}
    for uid, mid, on in db.session.query(UserModule.user_id, UserModule.module_id, UserModule.enabled):
        if uid in chosen:
            chosen[uid][mid] = on
    users_on = Counter(mid for mine in chosen.values() for mid, s in _states(mods, pol, mine).items() if s["enabled"])
    out = []
    for mid, m in mods.items():
        if m.custom and mid not in packages:
            continue  # another admin removed it a moment ago
        entry = {"id": mid, "name": m.name, "policy": pol[mid], "default_policy": m.default_policy,
                 "requires": list(m.requires), "users_on": users_on[mid], "users_total": len(chosen)}
        if m.custom:
            row = packages[mid]
            entry["custom"] = {**app_info(row), "size": row.size, "files": row.files,
                               "installed_at": row.installed_at.isoformat() + "Z",
                               "installed_by": names.get(row.installed_by), "can_undo": mid in kept,
                               "files_missing": not has_files(mid, row.version),
                               "saved": saved.get(mid, {"people": 0, "bytes": 0}),
                               "webhook": webhooks.summary(mid, row.manifest)}
        out.append(entry)
    return out


# ---- API ------------------------------------------------------------------------------------------------------------

bp = Blueprint("modules", __name__, url_prefix="/api")


def _module(module_id):
    if module_id not in switchable():
        raise APIError("Module not found", 404)
    return module_id


@bp.get("/modules")
@login_required
def list_mine(user):
    return jsonify(as_list(user))


@bp.put("/modules/<module_id>")
@login_required
def switch(user, module_id):
    _module(module_id)
    on = (request.get_json(silent=True) or {}).get("enabled")
    if not isinstance(on, bool):
        raise APIError("Send {\"enabled\": true|false}")
    try:
        set_choice(user, module_id, on)
    except ValueError as e:
        why = str(e)
        if why == "locked":
            raise APIError("Your admin manages this module", 403)
        mods = switchable()
        dep = mods[why.split(":", 1)[1]].name
        raise APIError(f"{mods[module_id].name} needs {dep}, which your admin has turned off", 409)
    return jsonify(as_list(user))


@bp.get("/admin/modules")
@admin_required
def admin_list(admin):
    return jsonify(admin_summary())


@bp.put("/admin/modules/<module_id>")
@admin_required
def admin_set(admin, module_id):
    _module(module_id)
    policy = (request.get_json(silent=True) or {}).get("policy")
    if policy not in POLICIES:
        raise APIError("policy must be one of: " + ", ".join(POLICIES))
    set_policy(module_id, policy)
    return jsonify(admin_summary())


@bp.post("/admin/modules/packages")
@admin_required
def admin_install(admin):
    """Install a custom module, or a new version of one: multipart "file" (a zip), or the zip as the body.

    Two more form fields: "for", the id of the module this should be a version of, and "sure" ("1"). Without sure, a zip that
    may not be the one the admin means gets 409 {error, code, name, version, installed} and changes nothing. code:
    other_module (it holds another one than "for"), older (than the version that runs) or same_version (as the one that
    runs, which this one would replace). name (with its name_localized, if it has one) and version are the zip's; installed
    is the version that runs of the module in the zip, or null."""
    from .custom import AskFirst, PackageError, install

    upload = request.files.get("file")
    data = upload.read() if upload else request.get_data(cache=False)
    if not data:
        raise APIError("Send the module's zip file")
    try:
        done = install(data, admin, set(ALL_MODULES), expected=request.form.get("for") or None,
                       sure=request.form.get("sure") == "1")
    except AskFirst as e:
        return jsonify({"error": str(e), **e.about}), 409
    except PackageError as e:
        raise APIError(str(e), 422) from None
    return jsonify({"installed": done, "modules": admin_summary()}), 201


@bp.post("/admin/modules/packages/<module_id>/undo")
@admin_required
def admin_undo(admin, module_id):
    """Go back to the version that ran before the last update."""
    from .custom import PackageError, use_previous

    try:
        use_previous(module_id)
    except PackageError as e:
        raise APIError(str(e), 409) from None
    return jsonify(admin_summary())


@bp.delete("/admin/modules/packages/<module_id>")
@admin_required
def admin_remove(admin, module_id):
    """Remove a custom module: its files, its policy, everyone's choice, what it kept for them and its gallery."""
    from .custom import remove

    if not remove(module_id):
        raise APIError("Custom module not found", 404)
    return jsonify(admin_summary())


def migration_dirs():
    """The modules' Alembic branches: app/modules/<id>/migrations/ of every module that has one, by id."""
    here = os.path.dirname(os.path.abspath(__file__))
    return [d for d in (os.path.join(here, m, "migrations") for m in sorted(os.listdir(here))) if os.path.isdir(d)]
