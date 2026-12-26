"""Export all notes as a zip of Markdown files, and import them back."""
import io
import json
import os
import re
import uuid
import zipfile

import yaml
from flask import Blueprint, current_app, jsonify, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

from .extensions import db
from .live import MAX_CONTENT
from .models import Image, Note, iso, utcnow
from .notes import COLORS_MAX, clean_tags, fold_folder
from .utils import APIError, login_required, parse_dt

bp = Blueprint("transfer", __name__, url_prefix="/api")

FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
# What this app writes there, also in the web app (src/backup/noteFile.js). Anything else belongs to the note's text.
SETTINGS = {"id", "title", "tags", "folder", "pinned", "archived", "color", "is_template", "locked", "shared_by",
            "reminder_at", "created_at", "edited_at", "updated_at"}
INFO = "notes.json"  # says that a zip is an export of this app
LEFT_OUT = "left-out.txt"
UPLOAD_LINK = re.compile(r"/uploads/((?:[\w-]+\.)+\w+)")
MAX_IMPORT_NOTES = 5000
# What a zip may hold, so a small file can't unpack into more than the server can take.
MAX_ENTRIES = 20_000
MAX_UNPACKED = 300 * 1024 * 1024
MAX_RATIO = 200  # unpacked size against the zip's own; text packs to about a fifth, pictures hardly at all
IMPORT_BATCH = 50  # notes saved at a time; other people's saves go in between


def _slug(text):
    s = re.sub(r"[^\w\- ]+", "", text or "").strip().replace(" ", "-")[:60]
    return s or "untitled"


@bp.get("/export")
@login_required
def export_notes(user):
    buf = io.BytesIO()
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        notes = Note.query.filter(Note.user_id == user.id, Note.deleted_at.is_(None)).all()
        locked = [n for n in notes if n.encrypted]
        for n in notes:
            if n.encrypted:
                continue
            meta = {
                "id": n.id, "title": n.title, "tags": fold_folder(n.tags, n.folder), "pinned": n.pinned,
                "archived": n.archived, "is_template": n.is_template,
                "created_at": iso(n.created_at), "updated_at": iso(n.updated_at),
                "edited_at": iso(n.edited_at or n.updated_at),
            }
            if n.color:
                meta["color"] = n.color
            if n.reminder_at:
                meta["reminder_at"] = iso(n.reminder_at)
            name = f"{_slug(n.title)}.md"
            i = 1
            while name.lower() in used:
                i += 1
                name = f"{_slug(n.title)}-{i}.md"
            used.add(name.lower())
            settings = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, width=float("inf"))
            body = f"---\n{settings}---\n{n.content or ''}"
            zf.writestr(f"notes/{name}", body)
        zf.writestr(INFO, json.dumps({"app": "Cloud Notepad", "version": 1, "exported_at": iso(utcnow())}, indent=2))
        if locked:
            names = "".join(f"- Locked note {n.id}, last edited {iso(n.edited_at or n.updated_at)}\n" for n in locked)
            zf.writestr(LEFT_OUT, "Locked notes are not in this export, because the server can't read them. To save them "
                                  f"too, unlock them in the app and export there: Settings, Export notes.\n\n{names}")
        upload_dir = current_app.config["UPLOAD_FOLDER"]
        for img in user.images:
            path = os.path.join(upload_dir, img.filename)
            if os.path.exists(path):
                zf.write(path, f"images/{img.filename}")
        # What custom modules keep for this person ({key: value} per module; not read back by an import).
        from .modules.custom import storage
        for module_id, data in storage.export(user.id).items():
            zf.writestr(f"modules/{module_id}.json", json.dumps(data, ensure_ascii=False, indent=2))
    buf.seek(0)
    stamp = utcnow().strftime("%Y%m%d-%H%M")
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"notes-export-{stamp}.zip")


class _FrontMatter(yaml.SafeLoader):
    """YAML where a date that doesn't exist (2020-13-45) stays the text it is, instead of failing the import."""


def _date(loader, node):
    try:
        return loader.construct_yaml_timestamp(node)
    except (ValueError, AttributeError):  # the second one for text marked as a date (!!timestamp soon)
        return loader.construct_scalar(node)


_FrontMatter.add_constructor("tag:yaml.org,2002:timestamp", _date)


def _others(block):
    """The lines of a front matter that aren't settings of this app, as they are written."""
    out, keep = [], False
    for line in block.splitlines():
        key = re.match(r"([^\s#-][^:]*):(?:\s|$)", line)
        if key:
            keep = key[1].strip("\"' ") not in SETTINGS
        if keep:
            out.append(line)
    return out


def _parse_md(text, filename):
    """(its settings, title, text) of a file. A file of this app gives back exactly the text the note had."""
    meta, ours = {}, False
    m = FRONT_MATTER.match(text)
    if m:
        try:
            meta = yaml.load(m.group(1), Loader=_FrontMatter)
        except (yaml.YAMLError, ValueError, RecursionError):  # ValueError: a date like 2024-02-31
            meta = None
        if not isinstance(meta, dict):  # not settings after all, but text between two lines
            meta, m = {}, None
    if m:
        ours = "created_at" in meta and "updated_at" in meta
        others = _others(m.group(1))
        text = text[m.end():]
        # Most apps put an empty line under the settings, as this one did while it still wrote folders.
        if not ours:
            text = text.lstrip("\r\n")
        elif "folder" in meta:
            text = text.removeprefix("\n")
        if others:
            text = "\n".join(["---", *others, "---", "" if ours else "\n"]) + text
    title = meta.get("title")
    if isinstance(title, (list, dict)) or not (title or (ours and "title" in meta)):
        h = re.match(r"\s*#\s+(.+)", text)
        title = h.group(1).strip() if h else os.path.splitext(os.path.basename(filename))[0]
    return meta, str(title or "")[:255], text


def _import_one(user, meta, title, content, now):
    note_id = meta.get("id")
    try:
        # Only text: a few lines of YAML can describe a list that str() would write out as gigabytes.
        note_id = str(uuid.UUID(note_id)) if isinstance(note_id, str) else None
    except ValueError:
        note_id = None
    if note_id and (db.session.get(Note, note_id) is not None or any(n.id == note_id for n in db.session.new)):
        note_id = None  # never overwrite: import as a new note
    def _dt(key):
        v = meta.get(key)
        try:
            return parse_dt(v if isinstance(v, str) else (v.isoformat() if v else None), key)
        except (APIError, AttributeError, OverflowError):
            return None
    note = Note(
        id=note_id or str(uuid.uuid4()), user_id=user.id, title=title, content=content,
        pinned=bool(meta.get("pinned", False)), archived=meta.get("archived") is True,
        is_template=meta.get("is_template") is True,
        color=(meta["color"].strip()[:COLORS_MAX] or None) if isinstance(meta.get("color"), str) else None,
        created_at=min(_dt("created_at") or now, now), updated_at=now, synced_at=now,
        edited_at=min(_dt("edited_at") or _dt("updated_at") or now, now),  # exports from before Dec 2026 have no edited_at
    )
    try:
        note.tags = fold_folder(clean_tags(meta.get("tags") if isinstance(meta.get("tags"), list) else []),
                                meta.get("folder") if isinstance(meta.get("folder"), str) else None)
    except APIError:
        note.tags = []
    rem = _dt("reminder_at")
    if rem and rem > now:
        note.reminder_at = rem
    from .notes import refresh_ocr_text
    refresh_ocr_text(note)
    db.session.add(note)


def _open_zip(data):
    """(zip, its files), or APIError when it holds more than a server should unpack. Read entries with _entry()."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = [i for i in zf.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, ValueError, NotImplementedError):
        raise APIError("Invalid zip file")
    total = sum(i.file_size for i in infos)
    if len(infos) > MAX_ENTRIES or total > MAX_UNPACKED or total > MAX_RATIO * len(data) + 1024 * 1024:
        raise APIError("The zip file unpacks to more than the server can take", 413)
    if any(i.filename.startswith("/") or ".." in i.filename.split("/") for i in infos):
        raise APIError("Invalid zip file")
    return zf, infos


def _entry(zf, info, limit):
    """A file's bytes, or None when it is larger than limit or can't be read. Asks for at most limit + 1 bytes, so an
    entry that is larger than it says stops early too."""
    try:
        with zf.open(info) as f:
            body = f.read(limit + 1)
    except Exception:  # noqa: BLE001  damaged or with a password; each way of packing raises errors of its own
        return None
    return body if len(body) <= limit else None


def _import_images(user, zf, infos, skipped):
    """Store an export's images again, by the same rules as an upload. Returns {old file name: new one}."""
    from .services.notes import save_upload

    renames = {}
    for info in infos:
        if not info.filename.startswith("images/"):
            continue
        base = os.path.basename(info.filename)
        if db.session.query(Image.id).filter_by(filename=base).first():
            continue  # already on this server, links still valid
        body = _entry(zf, info, current_app.config["MAX_CONTENT_LENGTH"])
        try:
            if body is None:
                raise APIError("File is too large", 413)
            renames[base] = save_upload(user, io.BytesIO(body), base, allow_files=True).filename
        except APIError:  # also when the person's storage is full
            skipped.append(info.filename)
    return renames


def _import_batch(user, parsed):
    """Save up to IMPORT_BATCH parsed notes in one short transaction, with the time of this batch: a device that syncs
    during a long import finds them the next time it asks for what is new."""
    now = utcnow()
    with db.session.no_autoflush:  # so nothing is written, and nobody has to wait, before the commit
        for meta, title, content in parsed:
            _import_one(user, meta, title, content, now)
    db.session.commit()
    return len(parsed)


def _once_locked(parsed):
    """The titles of notes that were locked where they come from. Only the app has the key to lock them again."""
    return [title for meta, title, _ in parsed if meta.get("locked") is True]


@bp.post("/import")
@login_required
def import_notes(user):
    try:
        file = request.files.get("file")
    except RequestEntityTooLarge:
        limit = current_app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        raise APIError(f"A file to import can be up to {limit} MB. Import a larger one in the app: Settings, Import "
                       "notes", 413)
    if file is None or not file.filename:
        raise APIError("No file provided (use multipart field 'file')")
    name = file.filename.lower()
    data = file.read()
    count, skipped, opened = 0, [], []
    if name.endswith(".zip"):
        zf, infos = _open_zip(data)
        renames = _import_images(user, zf, infos, skipped)
        own = any(i.filename == INFO for i in infos)
        # The web app's exports have the pictures and files in files/. Only the web app puts those back.
        skipped += [i.filename for i in infos if own and i.filename.startswith("files/")]
        texts = [i for i in infos if i.filename.lower().endswith((".md", ".markdown", ".txt"))
                 and not i.filename.startswith(("images/", "__MACOSX/"))  # (the second: what macOS adds for itself)
                 and not (own and (i.filename == LEFT_OUT or i.filename.startswith("files/")))]
        for start in range(0, min(len(texts), MAX_IMPORT_NOTES), IMPORT_BATCH):
            parsed = []
            for info in texts[start:min(start + IMPORT_BATCH, MAX_IMPORT_NOTES)]:
                body = _entry(zf, info, MAX_CONTENT * 4)
                text = body.decode("utf-8-sig", errors="replace") if body is not None else None
                if text is None or len(text) > MAX_CONTENT:
                    skipped.append(info.filename)
                    continue
                text = UPLOAD_LINK.sub(lambda m: "/uploads/" + renames.get(m[1], m[1]), text)
                parsed.append(_parse_md(text, info.filename))
            count += _import_batch(user, parsed)
            opened += _once_locked(parsed)
    elif name.endswith((".md", ".markdown", ".txt")):
        text = data.decode("utf-8-sig", errors="replace")
        if len(text) > MAX_CONTENT:
            raise APIError("Note is too long", 413)
        parsed = [_parse_md(text, file.filename)]
        count = _import_batch(user, parsed)
        opened = _once_locked(parsed)
    else:
        raise APIError("Upload a .zip export or a .md file", 415)
    return jsonify({"imported": count, **({"skipped": skipped[:100]} if skipped else {}),
                    **({"not_locked": opened[:100]} if opened else {})})
