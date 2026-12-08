"""The MCP tools, resources and prompts. Each tool runs through guard.make_runner()."""
import re
from datetime import timedelta
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.extensions import db
from app.models import NoteComment, NoteVersion, iso, utcnow
from app.services import notes as svc
from app.utils import APIError, parse_dt

from .guard import check_confirm, needs_confirmation
from .guard import confirm_token as make_token

MAX_READ = 20_000
MAX_WRITE = 200_000
MAX_BATCH = 20
LOCKED = ("This note is locked with the user's PIN and can only be opened in the Notes app. "
          "Its text is never available to AI apps.")

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
ADD = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
SET = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
SHARE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

NoteId = Annotated[str, Field(description="The note's id (a UUID), as returned by search_notes or list_notes")]
ConfirmToken = Annotated[str | None, Field(
    description="Leave empty on the first call. The tool then returns a preview and a confirm_token; after the "
                "user agrees, call again with the same arguments and that token.")]
Filter = Literal["exclude", "include", "only"]


# ---- formatting --------------------------------------------------------------

def _title(n):
    return n.title.strip() or "Untitled"


def _where(call, n):
    if n.user_id == call.user.id:
        return None
    owner = n.user.display_name or n.user.username if n.user else "someone"
    perm = n.permission_for(call.user)
    return f"shared by {owner} ({'you can edit' if perm == 'edit' else 'view only'})"


def _flags(call, n):
    bits = []
    if n.tags:
        bits.append("labels: " + ", ".join(n.tags))
    if n.pinned:
        bits.append("pinned")
    if n.archived:
        bits.append("archived")
    if n.is_template:
        bits.append("template")
    if n.color:
        bits.append(f"colour: {n.color}")
    if n.reminder_at:
        bits.append(f"reminder: {iso(n.reminder_at)}")
    w = _where(call, n)
    if w:
        bits.append(w)
    return bits


def _link(call, n):
    return f"{call.cfg['FRONTEND_URL']}/note/{n.id}"


def _snippet(n, size=200):
    text = re.sub(r"\s+", " ", (n.content or "")).strip()
    return text[:size] + ("…" if len(text) > size else "")


def note_line(call, n):
    if svc.is_locked(n):
        bits = [f"id `{n.id}`", f"updated {iso(n.updated_at)}"] + (["labels: " + ", ".join(n.tags)] if n.tags else [])
        return "- 🔒 Locked note · " + " · ".join(bits)
    head = f"- **{_title(n)}** · id `{n.id}` · updated {iso(n.updated_at)}"
    extra = _flags(call, n)
    out = head + ("".join(" · " + b for b in extra))
    snip = _snippet(n)
    return out + (f"\n  {snip}" if snip else "")


def note_full(call, n, offset=0):
    if svc.is_locked(n):
        raise ToolError(LOCKED)
    lines = [f"# {_title(n)}", f"id: {n.id}", f"updated_at: {iso(n.updated_at)}", f"link: {_link(call, n)}"]
    lines += _flags(call, n)
    if n.deleted_at:
        lines.append(f"in trash since {iso(n.deleted_at)}")
    content = n.content or ""
    part = content[offset:offset + MAX_READ]
    lines.append("---")
    lines.append(part if part else "(empty)")
    rest = len(content) - offset - len(part)
    if rest > 0:
        lines.append(f"\n[{rest} more characters. Call get_note with offset={offset + len(part)} to read on.]")
    return "\n".join(lines)


def _page(items, total, cursor, limit, call, empty):
    if not items:
        return empty
    out = "\n".join(note_line(call, n) for n in items)
    shown = cursor + len(items)
    if shown < total:
        out += f"\n\n{total - shown} more. Call again with cursor={shown}."
    return f"{total} note(s)\n\n" + out


def _tri(value):
    return {"exclude": False, "include": None, "only": True}[value]


def _readable(call, note_id, need="view"):
    n = svc.get_note(call.user, note_id, need)
    if n.purged:
        raise ToolError("That note was permanently deleted")
    return n


def _editable(call, note_id):
    n = _readable(call, note_id, "edit")
    if svc.is_locked(n):
        raise ToolError(LOCKED)
    if n.deleted_at is not None:
        raise ToolError("That note is in the trash. Restore it with restore_from_trash first.")
    return n


def _check_size(text, what="content"):
    if text is not None and len(text) > MAX_WRITE:
        raise ToolError(f"{what} is limited to {MAX_WRITE} characters")


def _when(value, field):
    try:
        return parse_dt(value, field) if value else None
    except APIError as e:
        raise ToolError(e.message + " (use ISO 8601, e.g. 2026-12-24T09:00:00Z)")


def _ids(note_ids):
    ids = list(dict.fromkeys(note_ids or []))
    if not ids:
        raise ToolError("Give at least one note id")
    if len(ids) > MAX_BATCH:
        raise ToolError(f"At most {MAX_BATCH} notes per call")
    return ids


def register(mcp, run, flask_app):
    def tool(**kw):
        # Plain Markdown text for the model; no duplicate {"result": ...} structured copy.
        return mcp.tool(structured_output=False, **kw)

    # ---- read ------------------------------------------------------------------

    @tool(annotations=READ, title="Search notes")
    async def search_notes(
        query: Annotated[str, Field(description="Words to find in titles, text, labels and text inside images; "
                                                "empty to filter only")] = "",
        label: Annotated[str | None, Field(description="Only notes with this label")] = None,
        archived: Annotated[Filter, Field(description="Archived notes: exclude (default), include or only")] = "exclude",
        templates: Annotated[Filter, Field(description="Templates: exclude (default), include or only")] = "exclude",
        shared_with_me: Annotated[bool | None, Field(
            description="true: only notes others shared with the user; false: only the user's own")] = None,
        updated_after: Annotated[str | None, Field(description="ISO 8601 date-time")] = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        cursor: Annotated[int, Field(ge=0, description="From the previous page's 'call again' hint")] = 0,
    ) -> str:
        """Search the user's notes (and notes shared with them). Returns titles, ids, labels and a short snippet;
        call get_note for the full text. Locked notes are never searched."""
        def fn(call):
            notes, total = svc.search(call.user, text=query.strip() or None, label=label, archived=_tri(archived),
                                      is_template=_tri(templates), shared_with_me=shared_with_me,
                                      updated_after=_when(updated_after, "updated_after"), limit=limit, offset=cursor)
            call.count = len(notes)
            return _page(notes, total, cursor, limit, call, "No notes match.")
        return await run("search_notes", "read", fn)

    @tool(annotations=READ, title="List recent notes")
    async def list_notes(
        label: Annotated[str | None, Field(description="Only notes with this label")] = None,
        archived: Annotated[Filter, Field(description="Archived notes: exclude (default), include or only")] = "exclude",
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        cursor: Annotated[int, Field(ge=0)] = 0,
    ) -> str:
        """List notes, pinned first then most recently updated, optionally under one label."""
        def fn(call):
            notes, total = svc.search(call.user, label=label, archived=_tri(archived), is_template=False,
                                      limit=limit, offset=cursor)
            call.count = len(notes)
            return _page(notes, total, cursor, limit, call, "No notes yet.")
        return await run("list_notes", "read", fn)

    @tool(annotations=READ, title="Read a note")
    async def get_note(note_id: NoteId,
                       offset: Annotated[int, Field(ge=0, description="Character offset for long notes")] = 0) -> str:
        """Read one note in full (Markdown), with its labels, reminder, sharing and updated_at. Long notes come in
        20,000-character parts. Keep updated_at if you plan to call update_note."""
        def fn(call):
            n = _readable(call, note_id)
            call.touched(n.id)
            return note_full(call, n, offset)
        return await run("get_note", "read", fn)

    @tool(annotations=READ, title="List labels")
    async def list_labels() -> str:
        """All labels on the user's notes, with how many notes carry each. Nested labels use "parent/child"."""
        def fn(call):
            rows = svc.labels(call.user)
            call.count = len(rows)
            return "\n".join(f"- {name} ({n})" for name, n in rows) or "No labels yet."
        return await run("list_labels", "read", fn)

    @tool(annotations=READ, title="Find backlinks")
    async def get_backlinks(note_id: NoteId) -> str:
        """Notes that link to this note with [[wiki links]]."""
        def fn(call):
            n = _readable(call, note_id)
            found = svc.backlinks(call.user, n)
            call.touched(n.id)
            return "\n".join(note_line(call, m) for m in found) or "No notes link here."
        return await run("get_backlinks", "read", fn)

    @tool(annotations=READ, title="List versions")
    async def list_versions(note_id: NoteId) -> str:
        """A note's saved versions, newest first. Versions saved just before an AI app edited the note say so."""
        def fn(call):
            n = _readable(call, note_id)
            if svc.is_locked(n):
                raise ToolError(LOCKED)
            call.touched(n.id)
            vs = n.versions.all()
            if not vs:
                return "No saved versions."
            return "\n".join(f"- version {v.id} · {iso(v.created_at)} · {len(v.content or '')} chars · "
                             f"{v.title or 'Untitled'}" + (f" · saved before {v.source} edited" if v.source else "")
                             for v in vs)
        return await run("list_versions", "read", fn)

    @tool(annotations=READ, title="Read a version")
    async def get_version(note_id: NoteId, version_id: int) -> str:
        """Read one saved version of a note."""
        def fn(call):
            n = _readable(call, note_id)
            if svc.is_locked(n):
                raise ToolError(LOCKED)
            v = db.session.get(NoteVersion, version_id)
            if v is None or v.note_id != n.id:
                raise ToolError("Version not found")
            call.touched(n.id)
            return f"# {v.title or 'Untitled'}\nversion {v.id} saved {iso(v.created_at)}\n---\n" + \
                (v.content or "")[:MAX_READ]
        return await run("get_version", "read", fn)

    @tool(annotations=READ, title="List comments")
    async def list_comments(note_id: NoteId,
                            include_resolved: Annotated[bool, Field()] = True) -> str:
        """Comments on a note, oldest first, with who wrote them, the quoted text they refer to, and whether
        they are resolved."""
        def fn(call):
            n = svc.comment_note(call.user, note_id)
            if svc.is_locked(n):
                raise ToolError(LOCKED)
            q = n.comments.filter(NoteComment.deleted_at.is_(None))
            if not include_resolved:
                q = q.filter(NoteComment.resolved.is_(False))
            rows = q.order_by(NoteComment.created_at).all()
            call.touched(n.id)
            call.count = len(rows)
            out = []
            for c in rows:
                who = (c.author.display_name or c.author.username) if c.author else "someone"
                line = f"- comment {c.id} · {who} · {iso(c.created_at)}" + (" · resolved" if c.resolved else "")
                if c.anchor:
                    line += f"\n  on: \"{c.anchor}\""
                out.append(line + f"\n  {c.body}")
            return "\n".join(out) or "No comments."
        return await run("list_comments", "read", fn)

    @tool(annotations=READ, title="List reminders")
    async def list_reminders(
        start: Annotated[str | None, Field(description="ISO 8601; default 7 days ago")] = None,
        end: Annotated[str | None, Field(description="ISO 8601; default 31 days ahead")] = None,
    ) -> str:
        """Notes with reminders between two dates, soonest first."""
        def fn(call):
            now = utcnow()
            s = _when(start, "start") or now - timedelta(days=7)
            e = _when(end, "end") or now + timedelta(days=31)
            if e < s or e - s > timedelta(days=400):
                raise ToolError("end must be after start, at most 400 days apart")
            notes = svc.reminders_between(call.user, s, e)
            call.count = len(notes)
            return "\n".join(note_line(call, n) for n in notes) or "No reminders in that range."
        return await run("list_reminders", "read", fn)

    @tool(annotations=READ, title="List templates")
    async def list_templates() -> str:
        """The user's note templates. Pass a template's id to create_note as template_id."""
        def fn(call):
            notes, total = svc.search(call.user, is_template=True, archived=None, shared_with_me=False, limit=50)
            call.count = len(notes)
            return "\n".join(note_line(call, n) for n in notes) or "No templates."
        return await run("list_templates", "read", fn)

    @tool(annotations=READ, title="List trash")
    async def list_trash() -> str:
        """Notes in the trash and when each will be deleted for good."""
        def fn(call):
            rows = svc.trash_list(call.user)
            call.count = len(rows)
            return "\n".join(note_line(call, n) + f"\n  deleted for good after {iso(at)}" for n, at in rows) \
                or "The trash is empty."
        return await run("list_trash", "read", fn)

    # ---- write -----------------------------------------------------------------

    @tool(annotations=ADD, title="Create a note")
    async def create_note(
        title: Annotated[str, Field(max_length=255)],
        content: Annotated[str, Field(description="Markdown. Checklists use '- [ ] item'.")] = "",
        labels: Annotated[list[str] | None, Field(description="Labels to add; nested labels use 'parent/child'")] = None,
        color: Annotated[str | None, Field(description="Optional note colour name, e.g. 'amber'")] = None,
        pinned: bool = False,
        reminder_at: Annotated[str | None, Field(description="ISO 8601 date-time for a reminder")] = None,
        template_id: Annotated[str | None, Field(
            description="Start from this template (from list_templates); title and content then add to it")] = None,
    ) -> str:
        """Create a new note owned by the user. Returns its id and link."""
        _check_size(content)

        def fn(call):
            body, tags = content, list(labels or [])
            if template_id:
                t = _readable(call, template_id)
                if svc.is_locked(t):
                    raise ToolError(LOCKED)
                body = (t.content or "") + (("\n\n" + content) if content else "")
                tags = list(dict.fromkeys(list(t.tags) + tags))
            data = {"title": title, "content": body, "tags": tags, "pinned": pinned}
            if color:
                data["color"] = color
            if reminder_at:
                data["reminder_at"] = iso(_when(reminder_at, "reminder_at"))
            n = svc.create(call.user, data, source=call.source, app_name=call.grant.name)
            call.touched(n.id)
            return f"Created \"{_title(n)}\" (id `{n.id}`, updated_at {iso(n.updated_at)}). {_link(call, n)}"
        return await run("create_note", "write", fn)

    @tool(annotations=ADD, title="Add to a note")
    async def append_to_note(
        note_id: NoteId,
        text: Annotated[str, Field(description="Markdown to add")],
        under_heading: Annotated[str | None, Field(
            description="Add at the end of the section with this heading text instead of the end of the note")] = None,
    ) -> str:
        """Add text to the end of a note, or to the end of one of its sections. Prefer this to update_note when
        adding: it never removes anything. A version of the note is saved first."""
        _check_size(text, "text")

        def fn(call):
            n = _editable(call, note_id)
            content = n.content or ""
            addition = text.strip("\n")
            if under_heading:
                lines = content.split("\n")
                target = under_heading.strip().lstrip("#").strip().lower()
                start = level = None
                for i, line in enumerate(lines):
                    m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
                    if m and start is None and m.group(2).strip().lower() == target:
                        start, level = i, len(m.group(1))
                    elif m and start is not None and len(m.group(1)) <= level:
                        end = i
                        break
                else:
                    end = len(lines)
                if start is None:
                    heads = [re.sub(r"^#+\s*", "", ln) for ln in lines if re.match(r"^#{1,6}\s", ln)]
                    raise ToolError("No heading called \"" + under_heading + "\". Headings: "
                                    + (", ".join(heads[:30]) or "none"))
                while end > start + 1 and not lines[end - 1].strip():
                    end -= 1
                gap = [""] if end < len(lines) and lines[end].strip() else []
                new = "\n".join(lines[:end] + [addition] + gap + lines[end:])
            else:
                new = content.rstrip("\n") + ("\n\n" if content.strip() else "") + addition + "\n"
            _check_size(new)
            svc.edit(call.user, n, {"content": new}, source=call.source)
            call.touched(n.id)
            return f"Added to \"{_title(n)}\" (updated_at {iso(n.updated_at)})."
        return await run("append_to_note", "write", fn)

    @tool(annotations=CHANGE, title="Find and replace in a note")
    async def replace_in_note(
        note_id: NoteId,
        find: Annotated[str, Field(min_length=1, description="Exact text to find; must appear exactly once")],
        replace: Annotated[str, Field(description="Replacement text (may be empty to delete)")],
    ) -> str:
        """Replace one exact piece of text in a note. Fails if the text appears zero times or more than once, so
        include enough surrounding words to make it unique. A version of the note is saved first."""
        def fn(call):
            n = _editable(call, note_id)
            count = (n.content or "").count(find)
            if count != 1:
                raise ToolError(f"The text appears {count} times; it must appear exactly once. "
                                "Quote more of the surrounding text.")
            new = n.content.replace(find, replace, 1)
            _check_size(new)
            svc.edit(call.user, n, {"content": new}, source=call.source)
            call.touched(n.id)
            return f"Replaced in \"{_title(n)}\" (updated_at {iso(n.updated_at)})."
        return await run("replace_in_note", "write", fn)

    @tool(annotations=CHANGE, title="Rewrite a note")
    async def update_note(
        note_id: NoteId,
        expected_updated_at: Annotated[str, Field(
            description="The updated_at from your last get_note. If the note changed since, nothing is "
                        "overwritten and you get the current version back.")],
        title: Annotated[str | None, Field(max_length=255, description="New title, or omit to keep")] = None,
        content: Annotated[str | None, Field(description="New full Markdown content, or omit to keep")] = None,
    ) -> str:
        """Replace a note's title and/or whole content. Use append_to_note or replace_in_note for smaller edits.
        A version of the note is saved first, so the user can undo this from History."""
        _check_size(content)

        def fn(call):
            n = _editable(call, note_id)
            expected = _when(expected_updated_at, "expected_updated_at")
            if expected is None or abs((n.updated_at - expected).total_seconds()) > 0.001:
                call.outcome = "error"
                call.summary = "edit conflict"
                return ("Not saved: the note changed since you read it. Here is the current version; apply your "
                        "change to it and call update_note again with its updated_at.\n\n" + note_full(call, n))
            data = {}
            if title is not None:
                data["title"] = title
            if content is not None:
                data["content"] = content
            if not data:
                raise ToolError("Give a new title or content")
            svc.edit(call.user, n, data, source=call.source)
            call.touched(n.id)
            return f"Saved \"{_title(n)}\" (updated_at {iso(n.updated_at)}). The previous text is in History."
        return await run("update_note", "write", fn)

    @tool(annotations=SET, title="Change note properties")
    async def set_note_properties(
        note_ids: Annotated[list[str], Field(description="1 to 20 note ids")],
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        color: Annotated[str | None, Field(description="Colour name, or 'none' to clear")] = None,
        is_template: bool | None = None,
    ) -> str:
        """Change labels, pin, archive, colour or template flag on up to 20 notes. Omitted fields stay as they are."""
        ids = _ids(note_ids)

        def fn(call):
            changed = []
            for nid in ids:
                n = _readable(call, nid, "edit")
                if n.deleted_at is not None:
                    raise ToolError(f"Note {nid} is in the trash")
                data = {}
                if add_labels or remove_labels:
                    drop = {t.lower() for t in (remove_labels or [])}
                    data["tags"] = [t for t in n.tags if t.lower() not in drop] + list(add_labels or [])
                for k, v in (("pinned", pinned), ("archived", archived), ("is_template", is_template)):
                    if v is not None:
                        data[k] = v
                if color is not None:
                    data["color"] = None if color.lower() == "none" else color
                if not data:
                    raise ToolError("Nothing to change")
                svc.edit(call.user, n, data)
                call.touched(n.id)
                changed.append(_title(n) if not svc.is_locked(n) else "Locked note")
            return f"Updated {len(changed)} note(s): " + ", ".join(changed)
        return await run("set_note_properties", "write", fn)

    @tool(annotations=SET, title="Set a reminder")
    async def set_reminder(
        note_id: NoteId,
        reminder_at: Annotated[str | None, Field(description="ISO 8601 date-time with time zone, or null to clear")],
    ) -> str:
        """Set or clear a note's reminder. The user gets a push notification at that time."""
        def fn(call):
            n = _readable(call, note_id, "edit")
            when = _when(reminder_at, "reminder_at")
            svc.edit(call.user, n, {"reminder_at": iso(when)})
            call.touched(n.id)
            return f"Reminder {'set for ' + iso(when) if when else 'cleared'}."
        return await run("set_reminder", "write", fn)

    @tool(annotations=CHANGE, title="Rename a label")
    async def rename_label(
        old: Annotated[str, Field(description="Current label name (case-insensitive)")],
        new: Annotated[str, Field(description="New label name")],
        confirm_token: ConfirmToken = None,
    ) -> str:
        """Rename a label on every note that has it; nested labels ("old/child") follow. Asks for confirmation."""
        args = {"old": old, "new": new}

        def fn(call):
            if not check_confirm(flask_app, call, "rename_label", args, confirm_token):
                n = sum(1 for name, c in svc.labels(call.user) if name.lower() == old.strip().lower()
                        or name.lower().startswith(old.strip().lower() + "/"))
                if not n:
                    raise ToolError(f"No label called \"{old}\"")
                return needs_confirmation(call, f"This renames the label \"{old}\" to \"{new}\" on every note "
                                                f"({n} label(s) affected including nested ones).",
                                          make_token(flask_app, call, "rename_label", args))
            changed = svc.rename_label(call.user, old, new)
            call.count = changed
            call.summary = f"renamed label on {changed} note(s)"
            return f"Renamed \"{old}\" to \"{new}\" on {changed} note(s)."
        return await run("rename_label", "write", fn)

    @tool(annotations=ADD, title="Comment on a note")
    async def add_comment(
        note_id: NoteId,
        body: Annotated[str, Field(min_length=1, max_length=5000)],
        quote: Annotated[str | None, Field(description="Exact text in the note this comment is about")] = None,
    ) -> str:
        """Add a comment to a note (the user's own or one shared with them)."""
        def fn(call):
            n = svc.comment_note(call.user, note_id)
            if svc.is_locked(n):
                raise ToolError(LOCKED)
            if quote and quote not in (n.content or ""):
                raise ToolError("The quoted text is not in the note")
            c = svc.add_comment(call.user, n, body, quote)
            call.touched(n.id)
            return f"Comment {c.id} added to \"{_title(n)}\"."
        return await run("add_comment", "write", fn)

    @tool(annotations=SET, title="Resolve a comment")
    async def resolve_comment(note_id: NoteId, comment_id: int, resolved: bool = True) -> str:
        """Mark a comment resolved (or reopen it)."""
        def fn(call):
            n = svc.comment_note(call.user, note_id)
            svc.set_comment_resolved(call.user, n, comment_id, resolved)
            call.touched(n.id)
            return f"Comment {comment_id} {'resolved' if resolved else 'reopened'}."
        return await run("resolve_comment", "write", fn)

    @tool(annotations=CHANGE, title="Restore an old version")
    async def restore_version(note_id: NoteId, version_id: int, confirm_token: ConfirmToken = None) -> str:
        """Roll a note back to a saved version. The current text is saved as a version first. Asks for
        confirmation."""
        args = {"note_id": note_id, "version_id": version_id}

        def fn(call):
            n = _editable(call, note_id)
            v = db.session.get(NoteVersion, version_id)
            if v is None or v.note_id != n.id:
                raise ToolError("Version not found")
            call.touched(n.id)
            if not check_confirm(flask_app, call, "restore_version", args, confirm_token):
                return needs_confirmation(call, f"This replaces the current text of \"{_title(n)}\" "
                                                f"({len(n.content or '')} chars) with the version from "
                                                f"{iso(v.created_at)} ({len(v.content or '')} chars).",
                                          make_token(flask_app, call, "restore_version", args))
            svc.restore_version(call.user, n, version_id, source=call.source)
            return f"Restored \"{_title(n)}\" to the version from {iso(v.created_at)}."
        return await run("restore_version", "write", fn)

    @tool(annotations=SET, title="Restore from trash")
    async def restore_from_trash(note_id: NoteId) -> str:
        """Bring a note back from the trash."""
        def fn(call):
            n = _readable(call, note_id, "owner")
            svc.restore(call.user, n)
            call.touched(n.id)
            return f"Restored \"{_title(n) if not svc.is_locked(n) else 'Locked note'}\" from the trash."
        return await run("restore_from_trash", "write", fn)

    @tool(annotations=ADD, title="Upload an image")
    async def upload_image(
        data_base64: Annotated[str, Field(description="The image file, base64-encoded (PNG, JPEG, GIF or WebP)")],
        filename: Annotated[str, Field(max_length=200)] = "image.png",
    ) -> str:
        """Store an image in the user's Notes uploads (counts against their storage quota) and return Markdown to
        embed it in a note with create_note, append_to_note or update_note. Text in the image becomes
        searchable."""
        if len(data_base64) > 15_000_000:
            raise ToolError("Image is too large (10 MB limit)")

        def fn(call):
            img = svc.save_base64_image(call.user, data_base64, filename)
            call.summary = f"uploaded {img.size} bytes"
            base = call.cfg.get("PUBLIC_URL") or call.cfg["OAUTH_ISSUER"]
            alt = re.sub(r"[\[\]]", "", filename.rsplit(".", 1)[0])[:60] or "image"
            return f"Uploaded. Embed it with:\n\n![{alt}]({base}/uploads/{img.filename})"
        return await run("upload_image", "write", fn)

    # ---- trash -----------------------------------------------------------------

    @tool(annotations=CHANGE, title="Move notes to the trash")
    async def trash_note(note_ids: Annotated[list[str], Field(description="1 to 20 note ids")],
                         confirm_token: ConfirmToken = None) -> str:
        """Move up to 20 of the user's own notes to the trash. They can be restored for 30 days, then are deleted
        for good. Asks for confirmation."""
        ids = _ids(note_ids)
        args = {"note_ids": sorted(ids)}

        def fn(call):
            notes = []
            for nid in ids:
                n = _readable(call, nid, "owner")
                if n.deleted_at is None:
                    notes.append(n)
            if not notes:
                return "Those notes are already in the trash."
            names = ", ".join(_title(n) if not svc.is_locked(n) else "Locked note" for n in notes)
            if not check_confirm(flask_app, call, "trash_note", args, confirm_token):
                call.touched(*[n.id for n in notes])
                return needs_confirmation(call, f"This moves {len(notes)} note(s) to the trash: {names}. They "
                                                f"can be restored for {call.cfg['TRASH_RETENTION_DAYS']} days.",
                                          make_token(flask_app, call, "trash_note", args))
            for n in notes:
                svc.trash(call.user, n)
                call.touched(n.id)
            db.session.commit()
            call.count = len(notes)
            return f"Moved {len(notes)} note(s) to the trash: {names}. Use restore_from_trash to undo."
        return await run("trash_note", "trash", fn, extra=len(ids))

    # ---- share -----------------------------------------------------------------

    @tool(annotations=SHARE, title="Share a note")
    async def share_note(
        note_id: NoteId,
        username: Annotated[str | None, Field(description="Share with this Notes user")] = None,
        permission: Literal["edit", "view"] = "view",
        public_link: Annotated[bool, Field(description="Create a public read-only link anyone can open")] = False,
        confirm_token: ConfirmToken = None,
    ) -> str:
        """Share one of the user's notes with another Notes user, or create a public read-only link. Asks for
        confirmation."""
        if not username and not public_link:
            raise ToolError("Give a username or set public_link")
        args = {"note_id": note_id, "username": username, "permission": permission, "public_link": public_link}

        def fn(call):
            n = _readable(call, note_id, "owner")
            if svc.is_locked(n):
                raise ToolError(LOCKED)
            call.touched(n.id)
            if not check_confirm(flask_app, call, "share_note", args, confirm_token):
                what = []
                if username:
                    what.append(f"lets {username} {'edit' if permission == 'edit' else 'read'} it")
                if public_link:
                    what.append("creates a public link anyone with the address can open")
                return needs_confirmation(call, f"Sharing \"{_title(n)}\" " + " and ".join(what) + ".",
                                          make_token(flask_app, call, "share_note", args))
            out = []
            if username:
                svc.add_collaborator(call.user, n, username, permission)
                out.append(f"shared with {username} ({permission})")
            if public_link:
                sid = svc.share_link(call.user, n, True)
                out.append(f"public link: {svc.share_url(sid)}")
            call.summary = "; ".join(out)[:255]
            return f"\"{_title(n)}\": " + "; ".join(out) + "."
        return await run("share_note", "share", fn)

    @tool(annotations=CHANGE, title="Stop sharing a note")
    async def unshare_note(
        note_id: NoteId,
        username: Annotated[str | None, Field(description="Remove this person's access")] = None,
        public_link: Annotated[bool, Field(description="Turn off the public link")] = False,
        confirm_token: ConfirmToken = None,
    ) -> str:
        """Remove someone's access to one of the user's notes, or turn off its public link. Asks for confirmation."""
        if not username and not public_link:
            raise ToolError("Give a username or set public_link")
        args = {"note_id": note_id, "username": username, "public_link": public_link}

        def fn(call):
            from app.models import User
            n = _readable(call, note_id, "owner")
            call.touched(n.id)
            other = None
            if username:
                other = User.query.filter(db.func.lower(User.username) == username.strip().lower()).first()
                if other is None or n.collaborators.filter_by(user_id=other.id).first() is None:
                    raise ToolError(f"{username} does not have access to this note")
            if not check_confirm(flask_app, call, "unshare_note", args, confirm_token):
                what = ([f"removes {username}'s access"] if username else []) + \
                       (["turns off the public link"] if public_link else [])
                return needs_confirmation(call, f"For \"{_title(n)}\" this " + " and ".join(what) + ".",
                                          make_token(flask_app, call, "unshare_note", args))
            if other is not None:
                svc.remove_collaborator(call.user, n, other.id)
            if public_link:
                svc.share_link(call.user, n, False)
            return "Done."
        return await run("unshare_note", "share", fn)

    # ---- resources -------------------------------------------------------------

    @mcp.resource("note://{note_id}", name="note", title="A note", mime_type="text/markdown",
                  description="One note as Markdown")
    async def note_resource(note_id: str) -> str:
        def fn(call):
            n = _readable(call, note_id)
            call.touched(n.id)
            return note_full(call, n)
        return await run("read_resource", "read", fn)

    @mcp.resource("label://{name}", name="label", title="Notes under a label", mime_type="text/markdown",
                  description="Every note under one label, as Markdown (up to 100,000 characters)")
    async def label_resource(name: str) -> str:
        def fn(call):
            notes, _ = svc.search(call.user, label=name, archived=None, limit=200)
            parts, size = [], 0
            for n in notes:
                if svc.is_locked(n):
                    continue
                block = f"# {_title(n)}\n(id {n.id}, updated {iso(n.updated_at)})\n\n{n.content or ''}\n"
                if size + len(block) > 100_000:
                    parts.append("[More notes not shown; use search_notes with this label.]")
                    break
                parts.append(block)
                size += len(block)
            call.count = len(parts)
            return "\n---\n\n".join(parts) or f"No notes under \"{name}\"."
        return await run("read_resource", "read", fn)

    # ---- prompts ---------------------------------------------------------------

    @mcp.prompt(title="Summarise a label")
    def summarize_label(label: str) -> str:
        """Summarise everything under a label into one new note."""
        return (f"Use list_notes with label=\"{label}\" (and get_note for each) to read every note under the "
                f"label \"{label}\". Then write a concise summary with the key points, decisions and open "
                f"questions, citing note titles, and save it with create_note titled \"Summary: {label}\" with the "
                f"label \"{label}\". Show me the summary before saving.")

    @mcp.prompt(title="Weekly review")
    def weekly_review() -> str:
        """Notes changed and reminders due in the last and next 7 days."""
        return ("Give me a weekly review of my notes. Use search_notes with an empty query and updated_after set "
                "to 7 days ago, and list_reminders from 7 days ago to 7 days ahead. Group what changed by label, list reminders that are overdue or coming "
                "up, and suggest up to five follow-ups. Do not change any notes.")

    @mcp.prompt(title="Turn a note into a checklist")
    def notes_to_checklist(note_id: str) -> str:
        """Turn a note's action items into a new checklist note."""
        return (f"Read note {note_id} with get_note. Pull out every action item or to-do, and create a new note "
                f"with create_note titled \"Checklist: <original title>\" whose content is a Markdown checklist "
                f"('- [ ] item', one per line), keeping the original note's labels. Don't change the original.")

    @mcp.prompt(title="Meeting notes from a template")
    def meeting_notes(template_name: str, details: str) -> str:
        """Start a new note from one of my templates, filled from details I give."""
        return (f"Find my template named like \"{template_name}\" with list_templates. Create a new note from it "
                f"with create_note (template_id set) and fill its sections using these details:\n\n{details}\n\n"
                f"Keep the template's headings. Tell me the new note's title and link when done.")
