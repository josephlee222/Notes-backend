"""Export all notes as a zip of Markdown files, and import them back."""
import io
import json
import os
import re
import uuid
import zipfile

import yaml
from flask import Blueprint, current_app, jsonify, request, send_file

from .extensions import db
from .models import Image, Note, iso, utcnow
from .notes import clean_tags, fold_folder
from .utils import APIError, login_required, parse_dt

bp = Blueprint("transfer", __name__, url_prefix="/api")

FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)
MAX_IMPORT_NOTES = 5000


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
        for n in notes:
            meta = {
                "id": n.id, "title": n.title, "tags": n.tags, "folder": n.folder, "pinned": n.pinned,
                "created_at": iso(n.created_at), "updated_at": iso(n.updated_at),
            }
            if n.reminder_at:
                meta["reminder_at"] = iso(n.reminder_at)
            name = f"{_slug(n.title)}.md"
            i = 1
            while name in used:
                i += 1
                name = f"{_slug(n.title)}-{i}.md"
            used.add(name)
            body = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n\n" + (n.content or "")
            folder = f"notes/{_slug(n.folder)}/" if n.folder else "notes/"
            zf.writestr(folder + name, body)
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


def _parse_md(text, filename):
    meta = {}
    m = FRONT_MATTER.match(text)
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
            if not isinstance(meta, dict):
                meta = {}
        except yaml.YAMLError:
            meta = {}
        text = text[m.end():].lstrip("\n")
    title = meta.get("title")
    if not title:
        h = re.match(r"\s*#\s+(.+)", text)
        title = h.group(1).strip() if h else os.path.splitext(os.path.basename(filename))[0]
    return meta, str(title)[:255], text


def _import_one(user, meta, title, content, now):
    note_id = None
    try:
        if meta.get("id"):
            note_id = str(uuid.UUID(str(meta["id"])))
    except ValueError:
        note_id = None
    if note_id and db.session.get(Note, note_id) is not None:
        note_id = None  # never overwrite: import as a new note
    def _dt(key):
        v = meta.get(key)
        try:
            return parse_dt(v if isinstance(v, str) else (v.isoformat() if v else None), key)
        except (APIError, AttributeError):
            return None
    note = Note(
        id=note_id or str(uuid.uuid4()), user_id=user.id, title=title, content=content,
        pinned=bool(meta.get("pinned", False)),
        created_at=min(_dt("created_at") or now, now), updated_at=now, synced_at=now,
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


@bp.post("/import")
@login_required
def import_notes(user):
    file = request.files.get("file")
    if file is None or not file.filename:
        raise APIError("No file provided (use multipart field 'file')")
    now = utcnow()
    count = 0
    name = file.filename.lower()
    data = file.read()
    if name.endswith(".zip"):
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise APIError("Invalid zip file")
        # Re-host images from an export so links keep working
        upload_dir = current_app.config["UPLOAD_FOLDER"]
        renames = {}
        for info in zf.infolist():
            if info.filename.startswith("images/") and not info.is_dir():
                base = os.path.basename(info.filename)
                ext = os.path.splitext(base)[1].lower()
                mimes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                         ".webp": "image/webp", ".webm": "audio/webm", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
                         ".mp3": "audio/mpeg", ".wav": "audio/wav"}
                if ext not in mimes:
                    import mimetypes
                    if not re.match(r"^\.[a-z0-9]{2,5}$", ext):
                        continue
                    mimes[ext] = mimetypes.guess_type(f"x{ext}")[0] or "application/octet-stream"
                if db.session.query(Image.id).filter_by(filename=base).first():
                    continue  # already on this server, links still valid
                if user.storage_quota is not None and user.storage_used + info.file_size > user.storage_quota:
                    continue
                new_id = str(uuid.uuid4())
                new_name = f"{new_id}{'.jpg' if ext == '.jpeg' else ext}"
                with zf.open(info) as src, open(os.path.join(upload_dir, new_name), "wb") as dst:
                    dst.write(src.read())
                db.session.add(Image(id=new_id, user_id=user.id, filename=new_name, original_name=base,
                                     mime_type=mimes[ext],
                                     size=info.file_size))
                db.session.flush()
                renames[base] = new_name
        for info in zf.infolist():
            if info.is_dir() or not info.filename.lower().endswith((".md", ".markdown", ".txt")):
                continue
            if count >= MAX_IMPORT_NOTES:
                break
            text = zf.read(info).decode("utf-8", errors="replace")
            for old, new in renames.items():
                text = text.replace(f"/uploads/{old}", f"/uploads/{new}")
            meta, title, content = _parse_md(text, info.filename)
            _import_one(user, meta, title, content, now)
            count += 1
    elif name.endswith((".md", ".markdown", ".txt")):
        meta, title, content = _parse_md(data.decode("utf-8", errors="replace"), file.filename)
        _import_one(user, meta, title, content, now)
        count = 1
    else:
        raise APIError("Upload a .zip export or a .md file", 415)
    db.session.commit()
    return jsonify({"imported": count})
