"""Everything the server has of a person as a zip: notes as Markdown files, their files, and what custom modules keep.

The web app makes its own exports (src/backup/), which can also hold locked notes, and its import reads both. What
custom modules keep, and what was shared in them, is only in this one."""
import io
import json
import os
import re
import zipfile

import yaml
from flask import Blueprint, current_app, send_file

from .models import Note, iso, utcnow
from .notes import fold_folder
from .utils import login_required

bp = Blueprint("transfer", __name__, url_prefix="/api")

INFO = "notes.json"  # says that a zip is an export of this app
LEFT_OUT = "left-out.txt"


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
            if n.reminder_repeat:
                meta["reminder_repeat"] = n.reminder_repeat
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
        # What custom modules keep for this person ({key: value} per module), and what they shared in them (a list). Not
        # read back by an import.
        from .modules.custom import gallery, storage
        for module_id, data in storage.export(user.id).items():
            zf.writestr(f"modules/{module_id}.json", json.dumps(data, ensure_ascii=False, indent=2))
        for module_id, items in gallery.export(user).items():
            zf.writestr(f"modules/{module_id}.gallery.json", json.dumps(items, ensure_ascii=False, indent=2))
    buf.seek(0)
    stamp = utcnow().strftime("%Y%m%d-%H%M")
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"notes-export-{stamp}.zip")
