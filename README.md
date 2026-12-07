# Notes API

Flask + SQLite (SQLAlchemy, Alembic via Flask-Migrate) backend for the cloud notepad.
Production: `https://notes-api.cat2.link`. Frontend: `https://notes.cat2.link`.

## Running locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export FLASK_APP=wsgi.py ADMIN_USERNAME=admin ADMIN_PASSWORD=changeme
flask db upgrade && flask bootstrap-admin
flask run --port 5000
pip install pytest && pytest -q
```

## Configuration (env vars)

| Variable | Default | Notes |
|---|---|---|
| `SECRET_KEY` / `JWT_SECRET_KEY` | dev value | **Set a long random value in production.** |
| `DATA_DIR` | `./data` (`/data` in Docker) | Holds `notes.db` and `uploads/`. Mount as a volume. |
| `DATABASE_URL` | `sqlite:///$DATA_DIR/notes.db` | |
| `UPLOAD_FOLDER` | `$DATA_DIR/uploads` | |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | unset | Creates the first admin at startup **only if no admin exists**. |
| `ALLOW_REGISTRATION` | `true` | Public sign-up on/off. |
| `CORS_ORIGINS` | `https://notes.cat2.link,http://localhost:5173` | Comma-separated. |
| `PUBLIC_URL` | derived from request | Base for absolute image URLs, e.g. `https://notes-api.cat2.link`. |
| `JWT_EXPIRES_DAYS` | `30` | |
| `MAX_UPLOAD_MB` | `10` | |
| `DEFAULT_STORAGE_QUOTA_MB` | `100` | Image quota for new users; `0` = unlimited. |
| `FRONTEND_URL` | `https://notes.cat2.link` | Used for share links (`/s/<share_id>`). |
| `TRASH_RETENTION_DAYS` | `30` | Deleted notes are purged after this. |
| `VERSION_INTERVAL_SECONDS` / `MAX_VERSIONS_PER_NOTE` | `300` / `50` | Version history throttle and cap. |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | unset | Web Push keys. Generate with `flask generate-vapid`. |
| `VAPID_SUBJECT` | `https://notes.cat2.link` | `mailto:` or https contact for push services. |
| `REMINDER_POLL_SECONDS` | `30` | How often the worker checks for due reminders. |

The container also runs `flask worker` in the background, which sends due reminders and purges old trash.

Admin from the CLI: `flask create-admin <username>` (prompts for a password).

## Migrations

Edit `app/models.py`, then `flask db migrate -m "describe change"` and commit the file in `migrations/versions/`.
The container runs `flask db upgrade` on every start.

## Deploy (Coolify)

Dockerfile build pack, port 5000, persistent volume at `/data`. Set `SECRET_KEY`, `ADMIN_USERNAME`,
`ADMIN_PASSWORD`, `PUBLIC_URL`.

## API

All JSON. Auth uses `Authorization: Bearer <token>`. Errors are `{"error": "message"}` with an HTTP status
(400 validation, 401 not logged in / bad token, 403 forbidden or disabled account, 404, 409 conflict, 415 bad image).
Timestamps are ISO 8601 UTC with a `Z` suffix.

### Objects

```jsonc
// user
{ "id": 1, "username": "alice", "display_name": null, "is_admin": false, "is_active": true,
  "created_at": "...", "updated_at": "..." }   // admin endpoints add "note_count"

// note
{ "id": "uuid", "title": "", "content": "markdown", "pinned": false,
  "tags": ["work"], "folder": "Projects", "reminder_at": null, "reminder_sent": false,
  "share_id": null, "purged": false,
  "created_at": "...", "updated_at": "...", "deleted": false, "deleted_at": null }
// user also has storage_used (bytes) and storage_quota (bytes, null = unlimited)
```

### Public

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/health` | | `{status, time}` |
| GET | `/api/config` | | `{allow_registration, push_enabled, vapid_public_key, trash_retention_days}` |
| POST | `/api/auth/register` | `{username, password, display_name?}` | 201 `{token, user}` |
| POST | `/api/auth/login` | `{username, password}` | `{token, user}` |
| GET | `/uploads/<filename>` | | image file (public, immutable cache) |
| GET | `/api/shared/<share_id>` | | `{title, content, tags, updated_at, author_name}`; 404 if unshared/deleted |
| GET | `/api/push/vapid-public-key` | | `{key, public_key, enabled}` |

Usernames: 3-64 chars, letters/digits/`._-`, case-insensitive unique. Passwords: at least 6 chars.

### Account

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/auth/me` | | `user` |
| PUT | `/api/auth/me` | `{display_name?, current_password?, new_password?}` | `user` |
| DELETE | `/api/auth/me` | `{password}` | `{ok: true}`, deletes the account and its data |

### Notes (offline sync)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/notes` | | `{notes, server_time}`: non-deleted notes (`?include_deleted=true` for all) |
| GET | `/api/notes?since=<server_time>` | | `{notes, server_time}`: every note changed on the server after `since`, **including tombstones** |
| PUT | `/api/notes/<uuid>` | `{title?, content?, pinned?, deleted?, created_at?, updated_at?}` | 201 created / 200 stored note |
| POST | `/api/notes` | same, plus optional `id` | 201 / 200 |
| PATCH | `/api/notes/<uuid>` | partial fields | 200 |
| GET | `/api/notes/<uuid>` | | note |
| DELETE | `/api/notes/<uuid>` | | soft-deleted note (`deleted: true`) |

Sync model:

- Clients generate note ids (UUIDv4) so notes can be created offline; `PUT` is an upsert.
- Last write wins on `updated_at`: if the client sends an `updated_at` older than the stored one, the server keeps
  its copy and returns it with 200. **Always replace the local copy with the response body.**
  Client timestamps in the future are clamped to server time.
- `since` is compared against a server-side change time, not the client's `updated_at`, so edits made offline with
  older timestamps are still picked up by other devices. Store the `server_time` from each `GET /api/notes`
  response and pass it as the next `since`.
- Deletes are soft (tombstones) so other devices learn about them. `PUT` with `deleted: false` restores.

Notes also accept `tags` (string array), `folder` (string or null) and `reminder_at` (ISO or null).
Filter the list with `?tag=` or `?folder=`. Checklists are plain Markdown (`- [ ]` / `- [x]`).

### Tags and folders

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/tags` (or `/api/folders`) | | `{tags: [{name, count}], folders: [{name, count}]}` |
| POST | `/api/tags/rename` | `{from, to}` | `{updated}` |
| DELETE | `/api/tags/<name>` | | `{updated}` (removes the tag from all notes) |
| POST | `/api/folders/rename` | `{from, to}` | `{updated}` |
| DELETE | `/api/folders/<name>` | | `{updated}` (notes move to no folder) |

### Sharing

| Method | Path | Response |
|---|---|---|
| POST | `/api/notes/<id>/share` | `{share_id, url, note}`; url is `$FRONTEND_URL/s/<share_id>` |
| DELETE | `/api/notes/<id>/share` | note |

### Version history

The server saves the previous title/content when a note's text changes, at most once per 5 minutes per note,
keeping the latest 50.

| Method | Path | Response |
|---|---|---|
| GET | `/api/notes/<id>/versions` | `{versions: [{id, title, content, created_at, size}]}` newest first |
| GET | `/api/notes/<id>/versions/<vid>` | version |
| POST | `/api/notes/<id>/versions/<vid>/restore` | note (current text is saved as a version first) |

### Trash

| Method | Path | Response |
|---|---|---|
| GET | `/api/trash` | `{notes: [... with purge_at], retention_days}` |
| POST | `/api/notes/<id>/restore` | note (410 if purged). `PUT` with `deleted: false` also restores. |
| DELETE | `/api/notes/<id>/permanent` (or `?permanent=true`) | purged note |
| DELETE | `/api/trash` | `{purged: n}` |

A purged note stays as a tombstone (`deleted: true, purged: true`, content wiped) so other devices sync the
removal. Writes to a purged note are ignored.

### Export and import

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/export` | | zip: `notes/[folder/]<title>.md` with YAML front matter, plus `images/` |
| POST | `/api/import` | multipart `file`: `.zip` export or a `.md` file | `{imported: n}` |

Imports always create new notes. Images in an export zip are re-uploaded and links rewritten.

### Reminders (Web Push)

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/push/subscribe` | PushSubscription JSON, bare or as `{subscription}` | 201 `{ok}` |
| POST | `/api/push/unsubscribe` (or `DELETE /api/push/subscribe`) | `{endpoint}` | `{ok}` |
| POST | `/api/push/test` | | `{sent}` |

When `reminder_at` passes, every subscription of the note's owner gets one push with payload
`{title, body, note_id, url: "/note/<id>", tag: "reminder-<id>"}`, and the note's `reminder_sent` becomes true.
Changing `reminder_at` re-arms it.

### Images

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/uploads` | multipart, field `file` (jpeg/png/gif/webp, max 10 MB; 413 over quota) | 201 `{id, url, filename, original_name, mime_type, size, created_at}` |
| GET | `/api/uploads` | | `{images: [...]}` for the current user |
| DELETE | `/api/uploads/<id>` | | `{ok: true}` |

`url` is absolute, e.g. `https://notes-api.cat2.link/uploads/<uuid>.png`; embed it in markdown as `![alt](url)`.
Image URLs are public (unguessable names) so `<img>` tags work without auth headers.

### Admin (requires `is_admin`)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/admin/users` | | `{users: [...]}` |
| POST | `/api/admin/users` | `{username, password, display_name?, is_admin?, is_active?, storage_quota?}` | 201 user |
| GET | `/api/admin/users/<id>` | | user |
| PATCH | `/api/admin/users/<id>` | `{username?, display_name?, password?, is_admin?, is_active?, storage_quota?}` | user |
| DELETE | `/api/admin/users/<id>` | | `{ok: true}` (deletes their notes and images) |

The last active admin cannot be demoted, disabled or deleted, and admins cannot delete themselves.
`storage_quota` is in bytes (`null` = unlimited); `storage_quota_mb` is also accepted.
Disabling a user (`is_active: false`) blocks login and makes their existing tokens return 403.
