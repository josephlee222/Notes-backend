"""Custom modules: packages an admin installs, run by the apps in a sandboxed frame on their own origin.

A package is a zip with module.json at its root (or inside one top folder) and a static web bundle. Installing checks
the manifest and every file, then unpacks it to MODULES_DIR/<id>/<version>/; ext_host.py serves those files on
MODULES_EXT_ORIGIN, under an address that changes with what is in the package (stamp). A custom module is switched like
a built-in one (policies, people's choices); it starts off until the admin picks a policy. No package code runs on the
server.

module.json:
  id         lower case letters, digits and dashes, 3 to 32 characters, not a built-in module's id
  name       shown to people (1 to 60 characters); summary: optional, up to 200
  version    semver (1.2.3); hostApi: the slot and SDK contract it was built for (HOST_APIS)
  entry      the page the apps open (default index.html); icon: optional .svg or .png in the package
  permissions  what it may ask the apps for: notes.read, notes.write, labels.read, storage (storage.py), uploads (add
             pictures to the person's files, rpc.py), events (hear of note changes while open), webhooks, packages (offer a
             zip that it made to save or install, rpc.py; only its pages may run scripts made there, ext_host.py), gallery
             (what people on this server shared with it, and sharing more, gallery.py)
             ("ui" is implied)
  optionalPermissions  what it may ask for later, when someone wants the part that needs it (OPTIONAL_PERMISSIONS); it has
             to work without. None of them may be in "permissions" too
  slots      where it shows, each {type, entry?}: page, panel and note_action (title), codeblock (language; title and
             template, the text a new block starts with, are optional), settings, command (accepted, not shown yet)
  network    https origins it may connect to and load pictures from (ext_host.py); people are asked about each host
  webhook    with the webhooks permission: {url, events?, include?}, where note changes are sent (webhooks.py)
  name, summary and a slot's title and template may come in other languages too, as in a web app manifest:
  "name_localized": {"ja": "...", "zh-Hant": "..."}. All of them go to the apps, which show the one they speak.
"""
import base64
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from contextlib import contextmanager
from urllib.parse import urlsplit

from flask import current_app

from ...extensions import db
from ...models import ModuleData, ModuleGalleryItem, ModuleGrant, ModulePackage, ModulePolicy, UserModule, utcnow
from . import asked, webhooks

# 2 added notes.updateMany, labels.rename and more to notes.list (rpc.py), and code blocks that change their own text.
HOST_APIS = (1, 2)
# (Used with fullmatch: "$" also matches before a line break at the end. The web app's module-sdk/rules.mjs has the same
# rules for people who pack a module; change both.)
ID_RE = re.compile(r"[a-z][a-z0-9-]{2,31}")
VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})(-[0-9A-Za-z.-]{1,20})?")
LANG_RE = re.compile(r"[a-z][a-z0-9-]{0,29}")
PORT = r"(?::([1-9][0-9]{0,4}))?"
PERMISSIONS = ("notes.read", "notes.write", "labels.read", "storage", "uploads", "events", "webhooks", "packages", "gallery")
# What a module may leave until later. Not where notes are sent to: people agree to that word by word, before anything runs.
OPTIONAL_PERMISSIONS = tuple(p for p in PERMISSIONS if p != "webhooks")
SLOT_TYPES = ("page", "settings", "panel", "codeblock", "note_action", "command")
# Longest starting text for a new code block.
MAX_TEMPLATE = 2000
# A language tag ("ja", "zh-Hant", "pt-BR"), and how many of them one text may have.
TAG_RE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")
MAX_LANGUAGES = 30
# What module.json may hold in all: it goes to the app of everyone, each time it starts.
MAX_MANIFEST_KB = 100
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


class AskFirst(Exception):
    """A package that may not be the one the admin means: nothing is installed until they are sure. The message says why;
    about: {code, name, version, installed}, and name_localized if there is one, for the app to ask with (install)."""

    def __init__(self, message, **about):
        super().__init__(message)
        self.about = about


# ---- On disk ----------------------------------------------------------------------------------------------------------

def package_dir(module_id, version):
    return os.path.join(current_app.config["MODULES_DIR"], module_id, version)


_read = {}  # folder -> (which module.json was read, what is in it)


def installed(folder):
    """The module.json in an installed version's folder, or None when its files are gone, as after restoring a backup that
    didn't hold them. Read once, and again when another package took its place."""
    path = os.path.join(folder, "module.json")
    try:
        st = os.stat(path)
        which = (st.st_ino, st.st_mtime_ns, st.st_size)
        hit = _read.get(folder)
        if hit is None or hit[0] != which:
            with open(path, encoding="utf-8") as f:
                hit = _read[folder] = (which, json.load(f))
        return hit[1]
    except (OSError, ValueError):
        return None


def stamp(manifest):
    """The part of a version's address that says what is in its package, from the module.json in its folder. With it, a
    package that replaces another one of the same version has addresses of its own, and browsers may keep every file for good.
    None for a version installed before addresses had one: it keeps the address it had, because nothing else can come to be
    at that one any more."""
    return manifest.get("sha256", "")[:12] or None


def has_files(module_id, version):
    return installed(package_dir(module_id, version)) is not None


def by_age(folder):
    """What is in a folder that may not be there: [(seconds since it was touched, path)], the oldest first."""
    out = []
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        path = os.path.join(folder, name)
        try:
            out.append((time.time() - os.path.getmtime(path), path))
        except FileNotFoundError:
            pass  # gone since it was listed
    return sorted(out, reverse=True)


@contextmanager
def _one_at_a_time():
    """Only one package is installed, asked for, undone or removed at a time, whichever process it is in."""
    root = current_app.config["MODULES_DIR"]
    os.makedirs(root, exist_ok=True)
    # Whoever goes first may have to write, which something unsaved here would keep them from. And what is read from here on is
    # what they left.
    db.session.commit()
    with open(os.path.join(root, ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # until the file is closed
        yield


@contextmanager
def _in_place(final, files, manifest):
    """Unpacks a package into this folder. Files that were there make way in one step, and come back if the block fails."""
    os.makedirs(os.path.dirname(final), exist_ok=True)
    work = tempfile.mkdtemp(prefix=f".{os.path.basename(final)}-", dir=os.path.dirname(final))
    new, old = os.path.join(work, "new"), os.path.join(work, "old")
    try:
        for path, body in {**files, "module.json": json.dumps(manifest).encode()}.items():
            dest = os.path.join(new, *path.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(body)
        if os.path.exists(final):
            os.replace(final, old)
        try:
            os.replace(new, final)
            yield
        except BaseException:
            shutil.rmtree(final, ignore_errors=True)
            if os.path.exists(old):
                os.replace(old, final)
            raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---- Checking ---------------------------------------------------------------------------------------------------------

def _words(v, what, limit):
    if not isinstance(v, str) or not v.strip() or len(v.strip()) > limit:
        raise PackageError(f"module.json: {what} must be text of 1 to {limit} characters")
    return v.strip()


def _template(v, what):
    if not isinstance(v, str) or len(v) > MAX_TEMPLATE or "```" in v:
        raise PackageError(f"module.json: {what} must be text of up to {MAX_TEMPLATE} characters without ```")
    return v.strip("\n")


def _said(m, key, check, required=True):
    """A text people see, as {key: text}, with what it is in other languages under "<key>_localized". Empty when it isn't
    there and needn't be. check(text, what): the text as stored, or PackageError; every language has the same rules."""
    texts = m.get(f"{key}_localized")
    if m.get(key) is None and not required:
        if texts is not None:
            raise PackageError(f"module.json: \"{key}_localized\" needs a \"{key}\" too, for every other language")
        return {}
    out = {key: check(m.get(key), f"\"{key}\"")}
    if texts is not None:
        if not isinstance(texts, dict) or len(texts) > MAX_LANGUAGES or not all(map(TAG_RE.fullmatch, texts)):
            raise PackageError(f"module.json: \"{key}_localized\" must hold a text for each language, like "
                               f"{{\"ja\": \"...\", \"zh-Hant\": \"...\"}}, for up to {MAX_LANGUAGES} of them")
        if texts:
            out[f"{key}_localized"] = {tag: check(text, f"\"{tag}\" in \"{key}_localized\"") for tag, text in texts.items()}
    return out


def check_manifest(m, files, builtin_ids):
    """The manifest as stored, or PackageError. files: the package's paths (to check entry, icon, slot pages)."""
    if not isinstance(m, dict):
        raise PackageError("module.json must hold a JSON object")
    mid = m.get("id")
    if not isinstance(mid, str) or not ID_RE.fullmatch(mid):
        raise PackageError("module.json: \"id\" must be 3 to 32 lower case letters, digits or dashes, starting "
                           "with a letter")
    if mid in builtin_ids or mid in RESERVED_IDS:
        raise PackageError(f"\"{mid}\" is the id of a built-in module; choose another id")
    version = m.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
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

    def text(limit):
        return lambda v, what: _words(v, what, limit)

    out = {"id": mid, **_said(m, "name", text(60)), "version": version, "hostApi": host_api,
           "entry": page(m.get("entry", "index.html"), "\"entry\""), **_said(m, "summary", text(200), required=False)}
    icon = m.get("icon")
    if icon is not None:
        if not isinstance(icon, str) or icon not in files or not icon.endswith((".svg", ".png")):
            raise PackageError("module.json: \"icon\" must name an .svg or .png file in the package")
        out["icon"] = icon

    perms = m.get("permissions", [])
    if not isinstance(perms, list) or any(p not in PERMISSIONS and p != "ui" for p in perms):
        raise PackageError("module.json: \"permissions\" may hold " + ", ".join(PERMISSIONS))
    out["permissions"] = sorted({p for p in perms if p != "ui"})
    later = m.get("optionalPermissions", [])
    if not isinstance(later, list) or any(p not in OPTIONAL_PERMISSIONS for p in later):
        raise PackageError("module.json: \"optionalPermissions\" may hold " + ", ".join(OPTIONAL_PERMISSIONS))
    if both := sorted({*later} & {*perms}):
        raise PackageError(f"module.json: \"{both[0]}\" is in \"permissions\" and in \"optionalPermissions\"")
    if later:
        out["optionalPermissions"] = sorted({*later})

    slots = m.get("slots", [])
    if not isinstance(slots, list) or not slots or len(slots) > 20:
        raise PackageError("module.json: \"slots\" must list 1 to 20 places where the module shows")
    out["slots"], seen = [], set()
    for s in slots:
        if not isinstance(s, dict) or s.get("type") not in SLOT_TYPES:
            raise PackageError("module.json: each slot needs a \"type\": " + ", ".join(SLOT_TYPES))
        slot = {"type": s["type"], "entry": page(s.get("entry", out["entry"]), f"the {s['type']} slot's \"entry\"")}
        if s["type"] in ("page", "panel", "note_action", "command"):
            slot |= {"title": out["name"], **_said(s, "title", text(40), required=s["type"] != "page")}
        if s["type"] == "codeblock":
            lang = s.get("language")
            if not isinstance(lang, str) or not LANG_RE.fullmatch(lang) or lang in BUILT_IN_LANGUAGES:
                raise PackageError("module.json: a codeblock slot needs its own \"language\" (letters, digits, "
                                   "dashes; not mermaid or math)")
            slot["language"] = lang
            # What the apps' Insert menu calls the block, and the text a new one starts with.
            slot |= {"title": f"{out['name']} block", **_said(s, "title", text(40), required=False),
                     **_said(s, "template", _template, required=False)}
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
        found = re.fullmatch(rf"https://([a-z0-9.-]+){PORT}", origin) if isinstance(origin, str) else None
        if not found or ".." in found[1] or found[1].endswith(".") or int(found[2] or 443) > 65535:
            raise PackageError(f"module.json: \"{origin}\" in \"network\" must be an https origin, like "
                               "https://api.example.com (no path, no wildcard)")
        out["network"].append(origin)

    hook = m.get("webhook")
    if (hook is not None) != ("webhooks" in out["permissions"]):
        raise PackageError("module.json: \"webhook\" and the \"webhooks\" permission go together")
    if hook is not None:
        out["webhook"] = _check_webhook(hook, out["permissions"])
    if len(json.dumps(out, ensure_ascii=False).encode()) > MAX_MANIFEST_KB * 1024:
        raise PackageError(f"module.json: its texts are over {MAX_MANIFEST_KB} KB together")
    return out


def _check_webhook(hook, permissions):
    if not isinstance(hook, dict):
        raise PackageError("module.json: \"webhook\" must be an object with a \"url\"")
    url = hook.get("url")
    schemes = "https?" if current_app.config["MODULE_WEBHOOK_ALLOW_PRIVATE"] else "https"
    found = re.fullmatch(rf"{schemes}://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?{PORT}(?:/[!-~]*)?", url) \
        if isinstance(url, str) and len(url) <= 500 else None
    if not found or "#" in url or int(found[1] or 443) > 65535:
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


def optional(manifest):
    """What people may allow as well, when the module asks for it (rpc.consent). It runs without them."""
    return manifest.get("optionalPermissions", [])


def asked_before(module_id, manifest):
    """What the version before the active one asked for (the active one's own list when there is none)."""
    row = (ModulePackage.query.filter_by(module_id=module_id, active=False)
           .order_by(ModulePackage.installed_at.desc()).first())
    return asks(row.manifest if row else manifest)


def _member_path(info):
    name = info.filename
    if "\\" in name or name.startswith("/") or re.match(r"[A-Za-z]:", name) or len(name.encode()) > 200:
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
    except Exception:  # noqa: BLE001 - zipfile has a dozen ways to say so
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
    seen, folders = set(), set()  # in lower case: some systems see a.js and A.js as one file
    for info in infos:
        path = info.filename[len(prefix):]
        ext = os.path.splitext(path)[1].lower()
        if path != "module.json" and ext not in FILE_TYPES:
            raise PackageError(f"{path[:80]}: files of type \"{ext or 'none'}\" can't be in a package")
        name = path.lower()
        if name in seen:
            raise PackageError(f"{path[:80]} is in the package twice")
        seen.add(name)
        folders.update(name[:i] for i, c in enumerate(name) if c == "/")
        if info.flag_bits & 1:
            raise PackageError("The zip has a password; pack it without one")
        # Read at most what is left of the limit, so a zip bomb stops early whatever its headers claim.
        try:
            with z.open(info) as f:
                body = f.read(int(limit - total) + 1)
        except Exception:  # noqa: BLE001 - what it raises depends on what is broken, and on the compression
            raise PackageError(f"The zip is damaged or packed in a way this server can't read ({path[:80]}); "
                               "pack it again") from None
        total += len(body)
        if total > limit:
            raise PackageError(f"The package unpacks to more than {cfg['MODULE_MAX_UNZIPPED_MB']:g} MB")
        files[path] = body
    if clash := seen & folders:
        raise PackageError(f"{min(clash)[:80]} is both a file and a folder in the package")
    try:
        raw = json.loads(files.pop("module.json").decode("utf-8-sig"))
        json.dumps(raw, ensure_ascii=False).encode()  # half a character ("\ud83d") can't be kept
    except RecursionError:
        raise PackageError("module.json is nested too deeply") from None
    except ValueError as e:
        raise PackageError(f"module.json isn't valid JSON: {e}") from None
    return check_manifest(raw, set(files), builtin_ids), files


# ---- Installing -------------------------------------------------------------------------------------------------------

def _order(version):
    """A key that sorts versions as semver does: 1.10.0 after 1.9.0, and 2.0.0-beta.2 before 2.0.0."""
    numbers, _, pre = version.partition("-")
    parts = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")]
    return [int(n) for n in numbers.split(".")], not pre, parts


def _runs(active):
    """What the apps hear of the version that runs: a package may come under another name than it."""
    texts = {k: active.manifest[k] for k in ("name_localized",) if k in active.manifest}
    return {"version": active.version, "name": active.name, **texts, "permissions": asks(active.manifest)}


def _ask(manifest, active, expected, back):
    """AskFirst when this package may not be the one the admin means. active: the version of this module that runs now, or
    None; expected: the id of the module they were updating, if they said; back: it only brings back missing files."""
    mid, name, version = manifest["id"], manifest["name"], manifest["version"]
    about = {"name": name, "version": version, "installed": active.version if active else None,
             **{k: manifest[k] for k in ("name_localized",) if k in manifest}}
    if expected and expected != mid:
        other = active_packages().get(expected)
        raise AskFirst(f"This zip holds {name} {version}, not {other.name if other else expected}", code="other_module",
                       **about)
    if active is None or back:
        return
    about.update(id=mid, runs=_runs(active))
    if version == active.version:
        raise AskFirst(f"Version {version} of {name} is already installed; raise \"version\" in module.json to update it",
                       code="same_version", **about)
    if _order(version) < _order(active.version):
        raise AskFirst(f"This is version {version} of {name}, and the newer {active.version} is installed", code="older",
                       **about)


# An icon that goes along with what is in a package (look_at) may be so large.
MAX_ICON_KB = 60


def look_at(data, builtin_ids):
    """What is in a zip, without installing it: what the apps show before it is saved or installed. PackageError says what
    is wrong with it. code and installed: how it compares with what runs (against); icon: the picture itself, as a data:
    address; permissions as people are asked for them (asks), and optional, what it may ask for later."""
    manifest, files = read_package(data, builtin_ids)
    icon = files.get(manifest.get("icon"))
    if icon is not None and len(icon) <= MAX_ICON_KB * 1024:
        kind = FILE_TYPES[os.path.splitext(manifest["icon"])[1]]
        icon = f"data:{kind};base64,{base64.b64encode(icon).decode()}"
    else:
        icon = None
    texts = ("id", "name", "name_localized", "summary", "summary_localized", "version", "slots")
    return {**{k: manifest[k] for k in texts if k in manifest}, "icon": icon, "permissions": asks(manifest),
            "optional": optional(manifest), "files": len(files), "size": len(data),
            **against(manifest, active_packages().get(manifest["id"]))}


def against(about, active):
    """How a package (its manifest, or what look_at() said) compares with the version of its module that runs, or None:
    {code: same_version or older, as for AskFirst, or None when it is newer; installed: that version, with its own name}."""
    try:
        _ask(about, active, None, False)
        code = None
    except AskFirst as e:
        code = e.about["code"]
    return {"code": code, "installed": active and _runs(active)}


def install(data, admin, builtin_ids, expected=None, sure=False):
    """Install a package: a new module, or a version of one that then takes the place of the one that runs (which is kept,
    to undo it). What people chose, agreed to and saved stays. Returns its {id, version}.

    expected: the module it should be a version of. sure: the admin was asked and wants it. Otherwise AskFirst says when it
    is another module, an older version or the very one that runs, which it replaces: that has its own address (stamp).
    An installed version whose files are missing just gets them back."""
    manifest, files = read_package(data, builtin_ids)
    mid, version = manifest["id"], manifest["version"]
    sha = hashlib.sha256(data).hexdigest()
    with _one_at_a_time():
        rows = ModulePackage.query.filter_by(module_id=mid).order_by(ModulePackage.installed_at.desc()).all()
        active = next((r for r in rows if r.active), None)
        row = next((r for r in rows if r.version == version), None)
        back = (row is not None and not has_files(mid, version)
                and (row.active or active is not None and _order(version) < _order(active.version)))
        if not sure:
            _ask(manifest, active, expected, back)
        dropped, had = [], []
        with _in_place(package_dir(mid, version), files, {**manifest, "sha256": sha}):
            if row is None:
                row = ModulePackage(module_id=mid, version=version)
                db.session.add(row)
            row.name, row.host_api, row.manifest_json = manifest["name"], manifest["hostApi"], json.dumps(manifest)
            row.size, row.files, row.sha256 = sum(len(b) for b in files.values()), len(files), sha
            if not back:
                # Keep the version that was running, so this can be undone; drop the rest.
                for i, other in enumerate([r for r in rows if r is not row]):
                    other.active = False
                    if i >= 1:
                        dropped.append(other.version)
                        db.session.delete(other)
                row.active, row.installed_by, row.installed_at = True, admin.id, utcnow()
            if row.active:
                webhooks.sync_hook(mid, manifest)
                had = asked.fulfil(mid, sha, admin)
            db.session.commit()
        for old in dropped:
            shutil.rmtree(package_dir(mid, old), ignore_errors=True)
        asked.drop_zips(had)
        return {"id": mid, "version": version}  # not the row: another admin may remove it as soon as the lock is free


def use_previous(module_id):
    """Undo an update: the kept version becomes the active one again (and the newer one is removed)."""
    with _one_at_a_time():
        rows = ModulePackage.query.filter_by(module_id=module_id).order_by(ModulePackage.installed_at.desc()).all()
        if len(rows) < 2:
            raise PackageError("There is no earlier version to go back to")
        newest, previous = rows[0], rows[1]
        if not has_files(module_id, previous.version):
            raise PackageError(f"The files of version {previous.version} are missing; install its zip file again")
        gone = newest.version
        db.session.delete(newest)
        previous.active = True
        webhooks.sync_hook(module_id, previous.manifest)
        db.session.commit()
        shutil.rmtree(package_dir(module_id, gone), ignore_errors=True)


def remove(module_id):
    """Remove a custom module: its files, versions, policy, everyone's choice, what it kept for them and what they shared
    in it. Returns False if not installed. (Turning it off instead keeps all of that.)"""
    with _one_at_a_time():
        rows = ModulePackage.query.filter_by(module_id=module_id).all()
        if not rows:
            return False
        for row in rows:
            db.session.delete(row)
        ModulePolicy.query.filter_by(module_id=module_id).delete()
        UserModule.query.filter_by(module_id=module_id).delete()
        ModuleGrant.query.filter_by(module_id=module_id).delete()
        ModuleData.query.filter_by(module_id=module_id).delete()
        ModuleGalleryItem.query.filter_by(module_id=module_id).delete()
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
    on_disk = origin and installed(package_dir(row.module_id, row.version))
    if not on_disk:
        return None
    piece = stamp(on_disk)
    return f"{origin}/{row.module_id}/{row.version}/" + (f"{piece}/" if piece else "")


def app_info(row):
    """What the apps need to show and open a custom module (sent with /api/auth/me)."""
    return info_of(row.manifest, base_url(row))


def info_of(manifest, base):
    """app_info() of a package whose files are at this address, installed or not."""
    texts = ("name", "name_localized", "summary", "summary_localized", "version", "hostApi", "entry", "icon", "slots", "network")
    return {**{k: manifest[k] for k in texts if k in manifest}, **({"base": base} if base else {}),
            "permissions": asks(manifest), "optional": optional(manifest)}
