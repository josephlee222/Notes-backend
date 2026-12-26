"""Custom modules: packages an admin installs, run by the apps in a sandboxed frame on their own origin.

A package is a zip with module.json at its root (or inside one top folder) and a static web bundle. Installing checks
the manifest and every file, then unpacks it to MODULES_DIR/<id>/<version>/; ext_host.py serves those files on
MODULES_EXT_ORIGIN. A custom module is switched like a built-in one (policies, people's choices); it starts off
until the admin picks a policy. No package code runs on the server.

module.json:
  id         lower case letters, digits and dashes, 3 to 32 characters, not a built-in module's id
  name       shown to people (1 to 60 characters); summary: optional, up to 200
  version    semver (1.2.3); hostApi: the slot and SDK contract it was built for (HOST_APIS)
  entry      the page the apps open (default index.html); icon: optional .svg or .png in the package
  permissions  what it may ask the apps for: notes.read, notes.write, labels.read, storage (storage.py), events (hear
             of note changes while open), webhooks ("ui" is implied)
  slots      where it shows, each {type, entry?}: page, panel and note_action (title), codeblock (language; title and
             template, the text a new block starts with, are optional), settings, command (accepted, not shown yet)
  network    https origins it may connect to and load pictures from (ext_host.py); people are asked about each host
  webhook    with the webhooks permission: {url, events?, include?}, where note changes are sent (webhooks.py)
"""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from urllib.parse import urlsplit

from flask import current_app

from ...extensions import db
from ...models import ModuleData, ModuleGrant, ModulePackage, ModulePolicy, UserModule
from . import webhooks

# 2 added notes.updateMany, labels.rename and more to notes.list (rpc.py), and code blocks that change their own text.
HOST_APIS = (1, 2)
ID_RE = re.compile(r"^[a-z][a-z0-9-]{2,31}$")
VERSION_RE = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(-[0-9A-Za-z.-]{1,20})?$")
LANG_RE = re.compile(r"^[a-z][a-z0-9-]{0,29}$")
PERMISSIONS = ("notes.read", "notes.write", "labels.read", "storage", "events", "webhooks")
SLOT_TYPES = ("page", "settings", "panel", "codeblock", "note_action", "command")
# Longest starting text for a new code block.
MAX_TEMPLATE = 2000
# Fenced code languages the apps render themselves.
BUILT_IN_LANGUAGES = {"mermaid", "math", "latex", "katex", "tex"}
# Ids kept for built-in modules that may come later.
RESERVED_IDS = {"core", "custom", "admin", "settings", "notes", "api", "app", "ext", "module", "modules", "sdk"}
FILE_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".map": "application/json", ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".ico": "image/x-icon", ".woff2": "font/woff2",
    ".wasm": "application/wasm",
}


class PackageError(ValueError):
    """A package that can't be installed; the message says why, for the admin."""


def package_dir(module_id, version):
    return os.path.join(current_app.config["MODULES_DIR"], module_id, version)


def has_files(module_id, version):
    """False when an installed version's files are gone, as after restoring a backup that didn't hold them."""
    return os.path.isfile(os.path.join(package_dir(module_id, version), "module.json"))


# ---- Checking ---------------------------------------------------------------------------------------------------------

def _text(m, key, limit, required=True):
    v = m.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v.strip() or len(v.strip()) > limit:
        raise PackageError(f"module.json: \"{key}\" must be text of 1 to {limit} characters")
    return v.strip()


def check_manifest(m, files, builtin_ids):
    """The manifest as stored, or PackageError. files: the package's paths (to check entry, icon, slot pages)."""
    if not isinstance(m, dict):
        raise PackageError("module.json must hold a JSON object")
    mid = m.get("id")
    if not isinstance(mid, str) or not ID_RE.match(mid):
        raise PackageError("module.json: \"id\" must be 3 to 32 lower case letters, digits or dashes, starting "
                           "with a letter")
    if mid in builtin_ids or mid in RESERVED_IDS:
        raise PackageError(f"\"{mid}\" is the id of a built-in module; choose another id")
    version = m.get("version")
    if not isinstance(version, str) or not VERSION_RE.match(version):
        raise PackageError("module.json: \"version\" must be a version like 1.0.0")
    host_api = m.get("hostApi")
    if not isinstance(host_api, int) or isinstance(host_api, bool):
        raise PackageError("module.json: \"hostApi\" must be a whole number")
    if host_api > max(HOST_APIS):
        raise PackageError("This module needs a newer version of Notes (host API "
                           f"{host_api}; this server supports {max(HOST_APIS)})")
    if host_api not in HOST_APIS:
        raise PackageError(f"This module was built for host API {host_api}, which is no longer supported")

    def page(path, what):
        if not isinstance(path, str) or path not in files or not path.endswith(".html"):
            raise PackageError(f"module.json: {what} must name an .html file in the package")
        return path

    out = {"id": mid, "name": _text(m, "name", 60), "version": version, "hostApi": host_api,
           "entry": page(m.get("entry", "index.html"), "\"entry\"")}
    summary = _text(m, "summary", 200, required=False)
    if summary:
        out["summary"] = summary
    icon = m.get("icon")
    if icon is not None:
        if not isinstance(icon, str) or icon not in files or not icon.endswith((".svg", ".png")):
            raise PackageError("module.json: \"icon\" must name an .svg or .png file in the package")
        out["icon"] = icon

    perms = m.get("permissions", [])
    if not isinstance(perms, list) or any(p not in PERMISSIONS and p != "ui" for p in perms):
        raise PackageError("module.json: \"permissions\" may hold " + ", ".join(PERMISSIONS))
    out["permissions"] = sorted({p for p in perms if p != "ui"})

    slots = m.get("slots", [])
    if not isinstance(slots, list) or not slots or len(slots) > 20:
        raise PackageError("module.json: \"slots\" must list 1 to 20 places where the module shows")
    out["slots"], seen = [], set()
    for s in slots:
        if not isinstance(s, dict) or s.get("type") not in SLOT_TYPES:
            raise PackageError("module.json: each slot needs a \"type\": " + ", ".join(SLOT_TYPES))
        slot = {"type": s["type"], "entry": page(s.get("entry", out["entry"]), f"the {s['type']} slot's \"entry\"")}
        if s["type"] in ("page", "panel", "note_action", "command"):
            slot["title"] = _text(s, "title", 40, required=s["type"] != "page") or out["name"]
        if s["type"] == "codeblock":
            lang = s.get("language")
            if not isinstance(lang, str) or not LANG_RE.match(lang) or lang in BUILT_IN_LANGUAGES:
                raise PackageError("module.json: a codeblock slot needs its own \"language\" (letters, digits, "
                                   "dashes; not mermaid or math)")
            slot["language"] = lang
            # What the apps' Insert menu calls the block, and the text a new one starts with.
            slot["title"] = _text(s, "title", 40, required=False) or f"{out['name']} block"
            template = s.get("template")
            if template is not None:
                if not isinstance(template, str) or len(template) > MAX_TEMPLATE or "```" in template:
                    raise PackageError(f"module.json: a codeblock slot's \"template\" must be text of up to {MAX_TEMPLATE} "
                                       "characters without ```")
                slot["template"] = template.strip("\n")
        # One renderer per language, one entry per title elsewhere.
        key = (slot["type"], slot.get("language") or slot.get("title"))
        if key in seen or (slot["type"] in ("page", "settings") and any(k[0] == slot["type"] for k in seen)):
            raise PackageError(f"module.json: the {slot['type']} slot is listed twice")
        seen.add(key)
        out["slots"].append(slot)

    network = m.get("network", [])
    if not isinstance(network, list) or len(network) > 10:
        raise PackageError("module.json: \"network\" lists up to 10 https origins")
    out["network"] = []
    for origin in network:
        if not isinstance(origin, str) or not re.match(r"^https://[a-z0-9.-]+(:\d{1,5})?$", origin) \
                or ".." in origin or origin.endswith("."):
            raise PackageError(f"module.json: \"{origin}\" in \"network\" must be an https origin, like "
                               "https://api.example.com (no path, no wildcard)")
        out["network"].append(origin)

    hook = m.get("webhook")
    if (hook is not None) != ("webhooks" in out["permissions"]):
        raise PackageError("module.json: \"webhook\" and the \"webhooks\" permission go together")
    if hook is not None:
        out["webhook"] = _check_webhook(hook, out["permissions"])
    return out


def _check_webhook(hook, permissions):
    if not isinstance(hook, dict):
        raise PackageError("module.json: \"webhook\" must be an object with a \"url\"")
    url = hook.get("url")
    schemes = "https?" if current_app.config["MODULE_WEBHOOK_ALLOW_PRIVATE"] else "https"
    if not isinstance(url, str) or len(url) > 500 or \
            not re.match(rf"^{schemes}://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{{1,5}})?(/[!-~]*)?$", url) or "#" in url:
        raise PackageError("module.json: the webhook's \"url\" must be an https address, like "
                           "https://hooks.example.com/notes")
    events = hook.get("events", list(webhooks.EVENTS))
    if not isinstance(events, list) or not events or any(e not in webhooks.EVENTS for e in events):
        raise PackageError("module.json: the webhook's \"events\" may hold " + ", ".join(webhooks.EVENTS))
    include = hook.get("include", "ids")
    if include not in ("ids", "note"):
        raise PackageError("module.json: the webhook's \"include\" must be ids or note")
    if include == "note" and "notes.read" not in permissions:
        raise PackageError("module.json: a webhook that includes the note also needs notes.read")
    return {"url": url, "events": [e for e in webhooks.EVENTS if e in events], "include": include}


def hook_permission(hook):
    """The webhooks permission as people agree to it: what is sent and to which host. Sending more, or somewhere
    else, therefore asks them again."""
    return f"webhooks:{hook['include']}:{webhooks.host_of(hook['url'])}"


def asks(manifest):
    """What people are asked for: the permissions, and each host the module connects to ("network:<host>"), so that a
    version which talks to another one asks them again."""
    permissions = [hook_permission(manifest["webhook"]) if p == "webhooks" else p for p in manifest["permissions"]]
    return permissions + list(dict.fromkeys(f"network:{urlsplit(o).netloc}" for o in manifest["network"]))


def asked_before(module_id, manifest):
    """What the version before the active one asked for (the active one's own list when there is none)."""
    row = (ModulePackage.query.filter_by(module_id=module_id, active=False)
           .order_by(ModulePackage.installed_at.desc()).first())
    return asks(row.manifest if row else manifest)


def _member_path(info):
    name = info.filename
    if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name) or len(name) > 200:
        raise PackageError(f"The package has a file with a path that isn't allowed: {name[:80]}")
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts[:-1]) or parts[-1] in (".", ".."):
        raise PackageError(f"The package has a file with a path that isn't allowed: {name[:80]}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise PackageError(f"The package has a link ({name[:80]}); include the file itself instead")
    return name


def read_package(data, builtin_ids):
    """(manifest, {path: bytes}) from a zip's bytes, or PackageError."""
    cfg = current_app.config
    if len(data) > cfg["MODULE_MAX_ZIP_MB"] * 1024 * 1024:
        raise PackageError(f"The package is over {cfg['MODULE_MAX_ZIP_MB']:g} MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        infos = [i for i in z.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, ValueError):
        raise PackageError("This isn't a zip file") from None
    if len(infos) > cfg["MODULE_MAX_FILES"]:
        raise PackageError(f"The package has more than {cfg['MODULE_MAX_FILES']} files")
    names = [_member_path(i) for i in infos]
    names = [n for n in names if not n.startswith("__MACOSX/") and not n.endswith("/.DS_Store")
             and n != ".DS_Store"]
    infos = [i for i in infos if i.filename in set(names)]
    # module.json at the root, or every file inside one folder (a zipped folder).
    prefix = ""
    if "module.json" not in names:
        tops = {n.split("/", 1)[0] for n in names}
        if len(tops) == 1 and all("/" in n for n in names) and f"{next(iter(tops))}/module.json" in names:
            prefix = next(iter(tops)) + "/"
        else:
            raise PackageError("The package needs a module.json at its root")
    limit = cfg["MODULE_MAX_UNZIPPED_MB"] * 1024 * 1024
    files, total = {}, 0
    for info in infos:
        path = info.filename[len(prefix):]
        ext = os.path.splitext(path)[1].lower()
        if path != "module.json" and ext not in FILE_TYPES:
            raise PackageError(f"{path[:80]}: files of type \"{ext or 'none'}\" can't be in a package")
        if path in files or path.lower() in {p.lower() for p in files}:
            raise PackageError(f"{path[:80]} is in the package twice")
        # Read at most what is left of the limit, so a zip bomb stops early whatever its headers claim.
        with z.open(info) as f:
            body = f.read(int(limit - total) + 1)
        total += len(body)
        if total > limit:
            raise PackageError(f"The package unpacks to more than {cfg['MODULE_MAX_UNZIPPED_MB']:g} MB")
        files[path] = body
    try:
        raw = json.loads(files.pop("module.json").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PackageError(f"module.json isn't valid JSON: {e}") from None
    return check_manifest(raw, set(files), builtin_ids), files


# ---- Installing -------------------------------------------------------------------------------------------------------

def install(data, admin, builtin_ids):
    """Install a package: a new module, a new version of one, or an installed version whose files are missing (its
    data, policy and people's choices are kept). Returns its ModulePackage."""
    manifest, files = read_package(data, builtin_ids)
    mid, version = manifest["id"], manifest["version"]
    row = db.session.get(ModulePackage, (mid, version))
    if row is not None and has_files(mid, version):
        raise PackageError(f"Version {version} of {manifest['name']} is already installed; raise \"version\" in "
                           "module.json to update it")
    final = package_dir(mid, version)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=f".{version}-", dir=os.path.dirname(final))
    try:
        for path, body in files.items():
            dest = os.path.join(tmp, *path.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(body)
        with open(os.path.join(tmp, "module.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        if os.path.exists(final):  # left by an install that failed after unpacking
            shutil.rmtree(final)
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    about = {"name": manifest["name"], "host_api": manifest["hostApi"], "manifest_json": json.dumps(manifest),
             "size": sum(len(b) for b in files.values()), "files": len(files),
             "sha256": hashlib.sha256(data).hexdigest()}
    if row is not None:  # its files are back; everything else stays as it was
        for key, value in about.items():
            setattr(row, key, value)
        if row.active:
            webhooks.sync_hook(mid, manifest)
        db.session.commit()
        return row
    older = ModulePackage.query.filter_by(module_id=mid).order_by(ModulePackage.installed_at.desc()).all()
    for i, row in enumerate(older):
        row.active = False
        if i >= 1:  # keep the version that was running, so the update can be undone; drop the rest
            shutil.rmtree(package_dir(mid, row.version), ignore_errors=True)
            db.session.delete(row)
    row = ModulePackage(module_id=mid, version=version, active=True, installed_by=admin.id, **about)
    db.session.add(row)
    webhooks.sync_hook(mid, manifest)
    db.session.commit()
    return row


def use_previous(module_id):
    """Undo an update: the kept version becomes the active one again (and the newer one is removed)."""
    rows = ModulePackage.query.filter_by(module_id=module_id).order_by(ModulePackage.installed_at.desc()).all()
    if len(rows) < 2:
        raise PackageError("There is no earlier version to go back to")
    newest, previous = rows[0], rows[1]
    if not has_files(module_id, previous.version):
        raise PackageError(f"The files of version {previous.version} are missing; install its zip file again")
    shutil.rmtree(package_dir(module_id, newest.version), ignore_errors=True)
    db.session.delete(newest)
    previous.active = True
    webhooks.sync_hook(module_id, previous.manifest)
    db.session.commit()


def remove(module_id):
    """Remove a custom module: its files, versions, policy, everyone's choice, and what it kept for them. Returns
    False if not installed. (Turning it off instead keeps all of that.)"""
    rows = ModulePackage.query.filter_by(module_id=module_id).all()
    if not rows:
        return False
    for row in rows:
        db.session.delete(row)
    ModulePolicy.query.filter_by(module_id=module_id).delete()
    UserModule.query.filter_by(module_id=module_id).delete()
    ModuleGrant.query.filter_by(module_id=module_id).delete()
    ModuleData.query.filter_by(module_id=module_id).delete()
    webhooks.drop(module_id)
    db.session.commit()
    shutil.rmtree(os.path.join(current_app.config["MODULES_DIR"], module_id), ignore_errors=True)
    return True


# ---- Reading ----------------------------------------------------------------------------------------------------------

def active_packages():
    """{module id: active ModulePackage}, by name."""
    rows = ModulePackage.query.filter_by(active=True).order_by(ModulePackage.name).all()
    return {r.module_id: r for r in rows}


def base_url(row):
    """Where the apps load the module from, or None if it can't be opened now (they then say so)."""
    origin = current_app.config.get("MODULES_EXT_ORIGIN")
    return f"{origin}/{row.module_id}/{row.version}/" if origin and has_files(row.module_id, row.version) else None


def app_info(row):
    """What the apps need to show and open a custom module (sent with /api/auth/me)."""
    m = row.manifest
    return {k: v for k, v in {
        "name": m["name"], "summary": m.get("summary"), "version": row.version, "hostApi": row.host_api,
        "base": base_url(row), "entry": m["entry"], "icon": m.get("icon"), "permissions": asks(m),
        "slots": m["slots"], "network": m["network"],
    }.items() if v is not None}
