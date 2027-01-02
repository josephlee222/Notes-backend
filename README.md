# Notes API

Flask + SQLite (SQLAlchemy, Alembic via Flask-Migrate) backend for the cloud notepad.

SQLite runs in WAL mode with `synchronous=NORMAL` (commits don't wait for a disk sync; a power cut can lose
the last few commits but can't corrupt the file), a 16 MB page cache, a 128 MB memory map and in-memory temp
tables. The main worker runs `PRAGMA optimize` and a WAL checkpoint every hour.
Production: `https://notes-api.cat2.link`. Frontend: `https://notes.cat2.link`.

## Running locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export FLASK_APP=wsgi.py ADMIN_USERNAME=admin ADMIN_PASSWORD=changeme
flask db upgrade heads && flask bootstrap-admin
flask run --port 5000
pip install pytest && pytest -q
```

## Configuration (env vars)

| Variable | Default | Notes |
|---|---|---|
| `SECRET_KEY` / `JWT_SECRET_KEY` | dev value | **Set a long random value in production** (`openssl rand -hex 32`). The container doesn't start with the built-in value, because anyone can read it here; it warns about one shorter than 32 characters. If only one is set, it is used for both. |
| `DATA_DIR` | `./data` (`/data` in Docker) | Holds `notes.db`, `uploads/` and `modules/`. Mount as a volume. |
| `DATABASE_URL` | `sqlite:///$DATA_DIR/notes.db` | |
| `UPLOAD_FOLDER` | `$DATA_DIR/uploads` | |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | unset | Creates the first admin at startup **only if no admin exists**. |
| `ALLOW_REGISTRATION` | `true` | Public sign-up on/off. |
| `CORS_ORIGINS` | `https://notes.cat2.link,http://localhost:5173` | Comma-separated. |
| `PUBLIC_URL` | derived from request | Base for absolute image URLs, e.g. `https://notes-api.cat2.link`. |
| `JWT_EXPIRES_DAYS` | `30` | A device is signed out when it hasn't been used for this long. |
| `MAX_UPLOAD_MB` | `25` | |
| `DEFAULT_STORAGE_QUOTA_MB` | `100` | Image quota for new users; `0` = unlimited. |
| `FRONTEND_URL` | `https://notes.cat2.link` | Used for share links (`/s/<share_id>`). |
| `PUBLIC_NOINDEX` | `false` | `true` asks search engines to leave public notebooks out of their results (`X-Robots-Tag: noindex`). |
| `TRASH_RETENTION_DAYS` | `30` | Deleted notes are purged after this. |
| `UNUSED_FILES_DAYS` | `30` | Uploads that nothing has used for this many days are deleted (see [Unused files](#unused-files)); at least 7. `0` turns it off. |
| `VERSION_INTERVAL_SECONDS` / `MAX_VERSIONS_PER_NOTE` | `300` / `50` | Version history throttle and cap. |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | unset | Web Push keys. Generate with `flask generate-vapid`. |
| `VAPID_SUBJECT` | `https://notes.cat2.link` | `mailto:` or https contact for push services. |
| `REMINDER_POLL_SECONDS` | `30` | How often the worker checks for due reminders. |
| `OCR_ENABLED` / `OCR_LANG` | `true` / `eng` | Tesseract OCR of uploaded images (runs in the worker). `OCR_LANG` is what a picture is read as first; what that can't make sense of is read as Japanese and Chinese too, if those language packs are installed (they are in the container). |
| `BACKUP_ENABLED` | `true` | Nightly backup of the SQLite DB, uploads and custom modules. |
| `BACKUP_DIR` | `$DATA_DIR/backups` | Where archives are written (`/backups` volume in production). |
| `BACKUP_HOUR_UTC` / `BACKUP_KEEP` | `18` / `14` | When the nightly backup runs, and how many archives to keep (the newest ones, and the last one of each of that many days). |
| `BACKUP_S3_BUCKET`, `BACKUP_S3_ENDPOINT`, `BACKUP_S3_REGION`, `BACKUP_S3_ACCESS_KEY`, `BACKUP_S3_SECRET_KEY`, `BACKUP_S3_PREFIX` | unset | Optional off-server copy to any S3-compatible storage (R2, B2, AWS). |
| `LOGIN_MAX_PER_USERNAME` / `LOGIN_MAX_PER_IP` / `REGISTER_MAX_PER_IP` | `8` / `30` / `10` | Failed logins (and sign-ups) allowed per `RATE_LIMIT_WINDOW_MINUTES` (15) before 429 with `Retry-After`. The per-username count is per address, so guesses from elsewhere can't lock the owner out. |
| `LOGIN_MAX_PER_USERNAME_ALL` / `LOGIN_TURN_SECONDS` | `40` / `10` | Failed logins for one username across all addresses. Past it, addresses that have signed in to that account before (kept 90 days) go on as usual, others that failed are blocked, and new ones share one try every `LOGIN_TURN_SECONDS`. IPv6 addresses count by their /64 everywhere. |
| `PASSWORD_MIN_LENGTH` | `8` | For new passwords. Shorter ones from before keep working. |
| `WEB_WORKERS` / `WEB_THREADS` | `2` / `16` | gunicorn's processes and the threads of each: that many requests can be under way at once. |
| `RETIRED_CLIENT_AGENTS` | `okhttp/` | User-agent prefixes of retired apps (the old Android app): they can sign in and read, but writes get 410. Empty turns it off. |
| `TRUST_CF_CONNECTING_IP` | `true` | Use Cloudflare's `CF-Connecting-IP` as the visitor IP. |
| `LIVE_WS_ENABLED` / `LIVE_PORT` / `LIVE_WORKERS` | `true` / `8002` / `2` | The live server for WebSockets (see [Live editing](#live-editing)): on or off, its port inside the container and how many processes it has. |
| `WORKER_CHECK_ENABLED` / `WORKER_STALE_SECONDS` | `true` in Docker / `300` | `/api/health` returns 503 if a worker heartbeat is stale. |
| `MCP_ENABLED` | `true` | Starts the MCP server for AI apps. Admins can also switch it off at runtime in the Admin hub. |
| `MCP_RESOURCE_URL` | `https://notes-mcp.cat2.link/mcp` | The MCP endpoint's public URL; OAuth tokens are bound to it. |
| `OAUTH_ISSUER` | `https://notes-api.cat2.link` | This API's public origin, the OAuth issuer for AI apps. |
| `MCP_PORT` | `8001` | Port the MCP server listens on inside the container. |
| `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS` | resource host / `https://claude.ai,https://notes.cat2.link` | Extra Host headers and browser origins the MCP server accepts. |
| `MCP_ACCESS_TOKEN_SECONDS` / `MCP_REFRESH_TOKEN_DAYS` / `MCP_IDLE_REVOKE_DAYS` | `3600` / `60` / `90` | Token lifetimes; connections unused this many days are disconnected. |
| `MCP_CALLS_PER_MINUTE` / `MCP_WRITES_PER_MINUTE` / `MCP_WRITES_PER_DAY` | `120` / `30` / `1000` | Per-connection limits. |
| `MCP_TRASH_PER_HOUR` / `MCP_UPLOADS_PER_HOUR` / `OAUTH_MAX_PER_MINUTE` | `50` / `20` / `20` | More limits; the last is per IP for `/oauth/register`, `/oauth/token` and fetching a new app's metadata document. |
| `OAUTH_REGISTER_MAX_PER_DAY` | `50` | Apps one IP may register in a day. Apps nobody connected are deleted after 7 days. |
| `MCP_AUDIT_RETENTION_DAYS` | `90` | How long the AI activity log is kept. |
| `MCP_REFRESH_GRACE_SECONDS` | `30` | A rotated refresh token sent again within this time (a retry) gets new tokens; later reuse disconnects the app. |
| `MCP_REQUEST_TIMEOUT_SECONDS` / `MCP_SLOW_REQUEST_MS` | `120` / `2000` | MCP requests longer than the first are cut off with a 504; longer than the second are logged as warnings. Each MCP log line names the JSON-RPC method and tool. |
| `MCP_ACCESS_LOG` | `true` | One log line per MCP request and per tool call (tool, outcome, time taken; never note text or tokens). |
| `MCP_APPS_ENABLED` | `true` | Interactive cards (MCP Apps) in AI apps that can show them. `false` hides them everywhere, whatever the admin setting says. |
| `MCP_UI_IMAGE_ORIGIN` | `PUBLIC_URL` | The only origin cards may load images from (uploads). |

The container runs two supervised background workers (restarted automatically if they exit):
`flask worker main` (reminders, trash purge) and `flask worker slow` (OCR, backups, unused files), so long jobs
never delay reminders. `/api/health` includes `workers: {main, slow}` with heartbeat age.

### Backups

Backups are deduplicated: each nightly archive holds only the DB snapshot, the files of the installed custom modules and
the zips of those that wait for an admin (`modules/`), and an `uploads-manifest.txt`; uploads are copied once into
`$BACKUP_DIR/uploads/` and pruned when no kept archive references them. The snapshot is checked (`PRAGMA quick_check`)
before it counts as a backup, and a backup only starts with enough free space. A nightly backup that fails is tried again every 30 minutes, up to 5 times; one missed
because the server was down runs when it is back. The Admin page warns when the last good one is over 36 hours old.

To restore one, in a shell in the app's container (Coolify: Terminal):

```sh
flask restore-backup                                      # lists the backups
flask restore-backup notes-backup-20261224-180003.tar.gz  # checks it and prepares everything in /data/restore
```

Then stop the app and start it again within a day. `entrypoint.sh` puts the prepared data in place before anything opens
the database, brings an older database up to date (a backup from a newer version is refused) and logs
`[restore] ... is in place`. Use Stop and then Start: a restart or update that starts the new container while the old one
is still running does not swap anything, and says so in the log.

- If the server stops half-way through the swap, the next start finishes it; if a file can't be moved, everything is put back.
- The data from before is kept in `/data/before-restore-<time>/`, so there must be room for both.
  `flask restore-backup --undo` and a stop and start go back to it. It is deleted by the first good backup after 14 days.
- Devices that are signed in get the restored notes the next time they sync. A note made after the backup stays on the
  devices that have it, and is saved to the server again when it is edited there.
- `SECRET_KEY`, `JWT_SECRET_KEY` and the VAPID keys are only in the environment, not in a backup. Keep a copy: with
  other keys everyone is signed out, and reminders have to be turned on again on each device.
- If the app no longer starts, run the command in a container of its own with the same volumes and settings, then start the app:
  `docker run --rm -v <data volume>:/data -v <backup volume>:/backups -e BACKUP_DIR=/backups --entrypoint flask <image> restore-backup <name>`
- On a new server, copy the old `$BACKUP_DIR` (or the bucket, which has the same layout) into the new one first.

- Files deleted since the backup, by hand or as [unused](#unused-files), come back with it: a file stays in
  `$BACKUP_DIR/uploads/` as long as a kept archive lists it, so for about `BACKUP_KEEP` days after it was deleted. The
  days a file has been unused start again after a restore.

By hand, with the app stopped: **delete `/data/notes.db`, `/data/notes.db-wal` and `/data/notes.db-shm`** (or move them
away; SQLite would replay an old `-wal` file into the restored database and damage it), extract the archive's `notes.db`
and `modules/` into `/data`, copy the files listed in `uploads-manifest.txt` from `$BACKUP_DIR/uploads/` into
`/data/uploads/`, and start the app.

### Unused files

Removing a picture from a note doesn't delete it: the note's history may still show it, or the text may be on its way
to another note on a device that is offline. Once a night, after the hour of the backup, the slow worker looks for
uploads that nothing uses (`app/file_uses.py`). It marks them (`images.orphaned_at`), takes the mark off when one is used
again, and deletes file, thumbnails and row once every nightly look for `UNUSED_FILES_DAYS` (30) has found it unused. So
nothing goes in the first 30 days after this is turned on, and after a night without a look, or a restored backup, the
days start again.

- **In use** is a file whose name stands in any text in the database: notes of anyone (Trash included), old versions,
  what is being typed live, comments, marketplace templates, what custom modules keep and what people share in them. A new
  table or column with text counts by itself.
- **Locked notes** can't be read by the server. The files of a person with a locked note or a locked old version are never
  deleted by themselves, nor are those of the people they share or have shared notes with.
- An error ends the look with nothing deleted; it is tried again after an hour. Files with a name that isn't one the
  server gave are left alone.
- The log gets one line a night with numbers only: `Unused files: 12 of 480 uploads are used nowhere, 3 of them deleted
  (4.1 MB). 35 were left alone, because the server can't read all notes they may be in`.

What it can't know: a device that was offline for longer than that and still has the file in a note. The picture is
missing there then.

Admin from the CLI: `flask create-admin <username>` (prompts for a password).

## Migrations

Migrations are split into branches: `core` (in `migrations/versions/`) and one per feature module that has tables
(`ai`, `comments`, `live`, `marketplace`, `notebooks`), each in `app/modules/<id>/migrations/` and labelled with the
module's id. Alembic finds them all (`_module_migrations` in `app/__init__.py` sets `version_locations`), and each
module branch depends on the core revision its tables stand on.

Edit `app/models.py`, then name the branch the change belongs to, and commit the new file it writes:

```sh
flask db migrate -m "describe change" --head core@head        # users, notes and everything else
flask db migrate -m "describe change" --head comments@head    # lands in app/modules/comments/migrations/
```

A module that gets its first table starts a branch: a revision with `down_revision = None`,
`branch_labels = ("<id>",)` and `depends_on` the current core head, in `app/modules/<id>/migrations/` (copy one of
the existing ones). The existing branches start with an empty revision that adopts tables the core branch created
earlier, so no data moved. Switching a module on or off never changes the schema: every table always exists.

The container runs `flask db upgrade heads` (every branch) on every start; plain `flask db upgrade` stops with
"multiple heads". Each revision is one transaction (`migrations/env.py`): one that is interrupted leaves nothing behind and
runs again at the next start. To undo one branch: `flask db downgrade <id>@-1`.

An older image doesn't start on a database that a newer one has moved on ("Can't locate revision"). To go back, have the older
image ready, make a backup, run the downgrade in the running **new** container and start the older image at once: until it runs,
the new one may miss tables that it reads at every sign-in, and a restart of it migrates up again. The downgrade is
`flask db downgrade <the older image's newest revision>` for each branch that has moved on: that of the core does nothing for the
tables of a module.

Going back from `e4a7c2f9d1b6` to `c5e1a7d3f9b0` deletes the encrypted history of locked notes and the stored earlier locks;
the notes stay.
From `c8f2a5d9e3b7` to `f3b8d1c6a2e7` only since when each file has been unused is lost.
From `d7b3e9a1f5c2` (`flask db downgrade c8f2a5d9e3b7`) every reminder that repeats rings once more, at its next time, and
stops repeating: only the rules are lost.
From `e6c1b8d4f2a9` (`flask db downgrade d7b3e9a1f5c2`) what people chose in Settings > Appearance is no longer on the server; their
devices keep it, and send it again after the next upgrade. Nobody can use the app from then until the older image runs.
From `b9d2f4a6c8e1`, which has tables of custom modules only (`flask db downgrade a8f1c3e5b7d9`), what people asked an admin to
install and all that they shared in modules' galleries is deleted. Nobody can sign in from then until the older image runs.

## Deploy (Coolify)

Dockerfile build pack, port 5000, persistent volume at `/data`. Set `SECRET_KEY`, `ADMIN_USERNAME`,
`ADMIN_PASSWORD`, `PUBLIC_URL`.

Each request under way takes one of `WEB_WORKERS` x `WEB_THREADS` threads, also while its body is still arriving. The web
app's nginx takes in whole bodies first, so slow visitors don't hold any. The API's own domains don't go through it: let
the proxy in front of them do the same (Traefik: a `buffering` middleware on the API's router) or give up on slow
requests soon.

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
  "tags": ["work"], "folder": "Projects", "reminder_at": null, "reminder_repeat": null, "reminder_sent": false,
  "share_id": null, "purged": false,
  "archived": false, "color": "amber", "is_template": false, "locked": false,
  "owner_id": 1, "owner_name": "alice", "permission": "owner", "collaborator_count": 0,
  "encrypted": null, "ocr_text": null, "created_by_app": null,
  "created_at": "...", "updated_at": "...", "edited_at": "...", "deleted": false, "deleted_at": null }
// updated_at is the note's version: it moves on when its text or a setting of its owner changes, and is only for syncing and
// conflict checks. (Sharing, comments and a collaborator's own settings don't move it; ?since= still brings the note.)
// edited_at is when its title or text was last written in: what people see and lists sort by. Pins, labels, colours,
// reminders, archive, trash, restoring from Trash, sharing, locking and unlocking never move it.
// user also has storage_used (bytes), storage_quota (bytes, null = unlimited), last_seen_at;
// /api/auth/me and login/register also return "lock" (opaque client JSON) and "old_locks" (the last five that were
// removed), and "appearance" ({at, look} or null, see Appearance).
// PUT /api/auth/me {lock, replaces, same_key}: replaces is the lock the device knows (null: none), else 409
// lock_changed with the current one; lock: null gets 409 locked_notes with a count while notes are still locked
```

### Public

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/health` | | `{status, time}` |
| GET | `/api/config` | | `{allow_registration, push_enabled, vapid_public_key, trash_retention_days}` |
| POST | `/api/auth/register` | `{username, password, display_name?}` | 201 `{token, user}` |
| POST | `/api/auth/login` | `{username, password}` | `{token, user}` |
| GET | `/uploads/<filename>` | | image file (public, immutable cache); `?w=320` or `?w=960` gives a resized WebP copy |
| GET | `/api/shared/<share_id>` | | `{title, content, updated_at, author_name}`; 404 if unshared/deleted. `tags` is always empty: labels are the owner's own business |
| GET | `/api/push/vapid-public-key` | | `{key, public_key, enabled}` |
| POST | `/api/csp-report` | browser CSP violation report (either format) | 204; logs one `csp-violation directive=… blocked=<scheme://host> page=<path>` line; 30/min per IP, 16 KB max |

Usernames: 3-64 chars (two letters are enough outside the Latin alphabet: 山田), letters/digits/`._-`, unique whatever their case, in
every language. New passwords: at least 8 chars.

### Account

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/auth/me` | | `user`, with a new `token` to use from now on when the request's own is over 7 days old: only a device nobody uses for `JWT_EXPIRES_DAYS` is signed out |
| PUT | `/api/auth/me` | `{display_name?, current_password?, new_password?, push_endpoint?}` | `user` |
| DELETE | `/api/auth/me` | `{password}` | `{ok: true}`, deletes the account and its data. People its notes were shared with get `revoked: true` for them at their next sync (the same when an admin deletes it) |
| POST | `/api/auth/logout-all` | `{keep_current?: true, push_endpoint?}` | `{ok, token?}`: signs out every other device |
| PUT | `/api/me/appearance` | `{at, look, changed?}` | `{at, look}`, the newest: see [Appearance](#appearance) |

Changing the password via `PUT /api/auth/me` signs out all other devices and returns a new `token` for this
device in the response: **store it**. An admin password reset also signs the user out everywhere. Revoked tokens
get 401 `"Session expired, please sign in again"`. Too many failed logins return 429 with `Retry-After`.
All three also forget the push subscriptions of the devices they sign out. Always send `push_endpoint`: this device's own
subscription endpoint, which is kept, or `null` when it has none. Without the key (earlier versions of the web app) no
subscription is forgotten.

### Notes (offline sync)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/notes` | | `{notes, server_time}`: non-deleted notes (`?include_deleted=true` for all) |
| GET | `/api/notes?since=<server_time>` | | `{notes, server_time}`: every note changed on the server after `since`, **including tombstones**. It looks `SYNC_OVERLAP` (10) seconds further back, for notes that were being saved during the last sync, so a note can come twice |
| PUT | `/api/notes/<uuid>` | `{title?, content?, pinned?, deleted?, created_at?, updated_at?, edited_at?, base_...}` | 201 created / 200 stored note; 404 for an unknown id without a title or text |
| POST | `/api/notes` | same, plus optional `id` | 201 / 200 |
| PATCH | `/api/notes/<uuid>` | partial fields | 200 |
| GET | `/api/notes/<uuid>` | | note |
| DELETE | `/api/notes/<uuid>` | | soft-deleted note (`deleted: true`) |
| POST | `/api/notes/settings` | `{items: [{id, <the changed settings>, base_settings, settings_at?}]}`, up to 500 | `{notes: [{id, updated_at, edited_at, deleted_at, reminder_sent, <the settings>}], errors: [{id, status, error}]}` |

Sync model:

- Clients generate note ids (UUIDv4) so notes can be created offline; `PUT` is an upsert.
- An edit says what it was made from, and the server works what was changed on the device into the note as it is now:
  the text by `base_title` / `base_content` (see "Offline edits" below), the settings by `base_settings`. **Always replace
  the local copy with the response body.** Client timestamps in the future are clamped to server time.
- **Settings and `base_settings`.** `pinned`, `archived`, `color`, `tags`, `reminder_at`, `reminder_repeat`, `is_template` and
  `deleted` are a note's settings (someone it is shared with has only the first six, their own). `base_settings` holds them as the client
  last got them from the server. Only one that differs from its base counts as changed, whatever the clocks say, so a
  device that hasn't heard of a new pin or label never takes it away:
  - pinned, archived, template and trash take the value that was sent;
  - labels are added, removed and respelled one by one, on the ones the note has now;
  - a colour or reminder that was changed on two devices is the later one's, by `settings_at` (when one of
    these two was last changed on the device; the other settings don't move it). The time of a reminder and its rule are one
    setting: send both. That one rang and went on to its next time is nobody's change.

  If anything of the note changed, `updated_at` becomes the server's time; if nothing did, the note stays as it is and
  nobody hears of it. `POST /api/notes/settings` does the same for many notes at once, without their text: locked notes
  are fine too, and view access is enough for your own six. Errors are per note: 404 (unknown, or not shared with you:
  send the whole note), 403 (a template or the trash, for someone else's note), 410 (deleted forever).
- `edited_at` in a `PUT` is when the text was last changed on the device. It counts only when the text really changes, and
  never moves the note's back or into the future. A client that sends none has its `updated_at` taken for it.
- Without `base_settings` (web apps from before Dec 2026) last write wins on `updated_at`: if it is older than the stored
  one, the server keeps its settings. What the owner set in the last minute (trash, labels, a pin...) still counts while
  others type in the note in live editing: every letter makes the note newer, but not its settings.
- `since` is compared against a server-side change time, not the client's `updated_at`, so edits made offline with
  older timestamps are still picked up by other devices. Store the `server_time` from each `GET /api/notes`
  response and pass it as the next `since`.
- Deletes are soft (tombstones) so other devices learn about them. `PUT` with `deleted: false` restores.

Notes also accept `tags` (string array), `reminder_at` (ISO or null) and `reminder_repeat` (a rule or null, see
[Reminders](#reminders-web-push)). Labels can nest with `/`
(e.g. `Work/Projects`), have up to 255 characters with everything above them and are deduplicated case-insensitively
(first spelling wins). A label always stands for itself and everything nested under it, whatever the case, in every language
(`app/labels.py`): in filters, public notebooks, label limits of AI apps and renames.
**Folders were merged into labels:** `folder` is always `null` now. If an old client sends a folder it is added
to `tags` instead, and existing folders were converted by a migration.
Notes also accept `archived`, `color` (string or null), `is_template` and `locked`.
Filter the list with `?tag=`, `?archived=true|false`, `?is_template=true|false`, and search with
`?q=words` (case-insensitive, every word must match title, content, tags or the text in its pictures; `3*4` also finds
the `3\*4` the editor writes for it, and `午前９時` also `午前9時`). Checklists are plain Markdown (`- [ ]` / `- [x]`).

`created_by_app` is the name of the AI app (MCP connection or access token) that created the note, or `null`.
It is set once when the note is created over MCP and can't be changed through the API.

### Emptying Trash, links, encryption

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/notes/bulk` | `{ids, action: "purge"}`, up to 500 ids | erases these notes for good (their owner only): `{notes: [erased], errors: [{id, error, status}]}` |

Links use `[[Note title]]`, `[[<note id>]]` or `[[target|label]]`.

Encrypted (locked) notes: set `encrypted` to an opaque ciphertext string (with empty `title`/`content`). When a note
becomes encrypted its readable versions, public link and collaborators are removed; while it is, sharing endpoints return
409 and it is left out of search, OCR and embeds. Send `encrypted: null` with the text to decrypt. Edits name the ciphertext
they were made from: see "Locked notes" under live editing below.

OCR: image uploads get `ocr_status` (`pending` → `done` / `failed`; `skipped` for audio) and `ocr_text`, and each
note's `ocr_text` holds the text of the images it embeds. `?q=` search includes it. When OCR finishes, affected notes
show up in the next `?since`. After a change of `OCR_LANG` or of how pictures are read, `flask read-pictures` counts the
pictures in notes and `flask read-pictures --write` has the slow worker read them again, about 5 a minute, newest first.
A picture keeps the text it has until a new reading finds one.

### Template marketplace

Template = `{id, title, description, content, tags, color, category, author_id, author_name, installs, created_at, updated_at, mine, hidden}`.
Categories: `work`, `personal`, `study`, `planning`, `other`. Everyone on the server sees a template, so the labels of its
note stay out of it: `tags` are only those sent on purpose.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/marketplace?q=&category=&sort=popular\|new&page=&per_page=` | | `{templates, total, page, per_page, categories: [{name, count}]}` |
| GET | `/api/marketplace/mine` | | `{templates}` (includes hidden ones) |
| GET | `/api/marketplace/<id>` | | template |
| POST | `/api/marketplace` | `{title, description, content, tags, color, category}` or `{note_id, ...overrides}` | 201 template |
| PUT | `/api/marketplace/<id>` | any of the above, or `{resync: true}` to copy the source note again | template (author only) |
| DELETE | `/api/marketplace/<id>` | | `{ok}` (author or admin) |
| POST | `/api/marketplace/<id>/install` | | template, `installs` incremented (the client creates the note) |
| POST | `/api/marketplace/<id>/report` | `{reason}` | 201 `{ok}` |
| GET | `/api/admin/marketplace?q=&reported=1&hidden=0&page=&per_page=` | | `{templates, total, page, per_page}` with `report_count`, `reports: [{user_id, reason, created_at}]`; `hidden=1` or `0`: only hidden ones, or none of them (admin) |
| PATCH | `/api/admin/marketplace/<id>` | `{hidden?, clear_reports?, category?}` | template (admin) |
| DELETE | `/api/admin/marketplace/<id>` | | `{ok}` (admin) |

Hidden templates disappear from browsing for everyone but their author and admins.

### Backups (admin)

| Method | Path | Response |
|---|---|---|
| GET | `/api/admin/backups` | `{enabled, destination, off_server, schedule, hour_utc, keep, last: {at, status, size, error, ...}, last_success_at, overdue, pending, history}`. `overdue`: automatic backups are on and the last good one is over 36 h old |
| POST | `/api/admin/backups/run` | 202 queued run (the worker starts it within ~30 s); 409 if one is already queued/running |

### Collaboration

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/notes/<id>/collaborators` | | `{owner, collaborators: [{user_id, username, display_name, permission}]}` |
| POST | `/api/notes/<id>/collaborators` | `{username, permission: "edit" \| "view"}` | 201 collaborator (owner only; re-POST changes permission) |
| DELETE | `/api/notes/<id>/collaborators/<user_id>` | | `{ok}`: owner removes anyone, a collaborator can remove themself |
| POST | `/api/notes/<id>/presence` | | `{note, editors: [{user_id, username, display_name}], server_time}` (call every ~3 s) |
| DELETE | `/api/notes/<id>/presence` | | `{ok}` when closing the editor |
| PATCH | `/api/notes/<id>/mine` | any of `{pinned, archived, color, tags, reminder_at, reminder_repeat}` | note as you see it; changes only your own settings (view access is enough) |

Shared notes appear in the collaborator's `GET /api/notes` and `?since`. `edit` collaborators can update and
restore versions; `view` gets 403 on writes. Only the owner can trash, purge, restore, public-share or manage
collaborators. When someone loses access, their next `?since` includes `{id, deleted: true, purged: true, revoked: true}`.
`editors` lists other users with presence in the last 10 seconds.

**Personal settings.** Pin, archive, colour, labels and reminder are each person's own: the owner's are stored on
the note, a collaborator's on their collaborator row. Every note response shows the caller's values; a
collaborator's PUT/PATCH/bulk changes to these fields change only theirs (and don't change the note's
`updated_at`), and their `?since` sync picks up the note when they change. Label lists, label rename/delete, label limits of
AI apps, the graph, search by label, `?tag=`/`?archived=` filters, what is listed first because it is pinned, the calendar
and reminder notifications use each person's own values. Template, lock
and encryption remain the owner's: collaborators' values are ignored (sync) or refused with 403 (AI apps). View access is
enough for these, for AI apps too (`set_note_properties`, `update_notes_matching`, `set_reminder`).

### Live editing

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/notes/<id>/live` | `{client, session, since, updates: [base64], cursor?}` | `{session, since, reset, permission, updates: [base64], state?, peers, updated_at}` |
| DELETE | `/api/notes/<id>/live?client=` | | `{ok}` when the editor closes |

Several people can type in a shared note at once. Each open editor holds a [Yjs](https://yjs.dev) document
with two `Y.Text`s, `title` and `content`, and calls `POST /live` about once a second (right away after typing)
with a random `client` id, the `session` and `since` from its last answer (`null` the first time) and the
updates it made since then. The answer has the other editors' updates after `since`, or the whole document as
`state` on the first call, after a compaction or when `session` changed (`reset: true`: start a new document
from `state`). `cursor` is `{anchor, head, field}` with base64 Yjs relative positions; `peers` lists the other
open editors in the last 10 s with `{client, user_id, username, display_name, color, cursor}`.
One update can be up to 2 MB.

The server copies the merged text into the note (so `?since` sync, search and history see it), so a live editor
leaves `title`/`content` out of its own `PUT`s. Edits that reach the note another way (a device that was offline,
an AI app, a module) are merged into the live document with a three-way merge against the text they
started from; where they overlap live edits, both are kept (the outside edit's lines are added, nothing is
dropped). History keeps the text from before a live session, then one version every 10 minutes and before a lot is deleted, named `Live: alice, bob` after who typed next. `view` collaborators can follow along but get 403 when sending updates; locked and deleted
notes return 409. Sessions idle for an hour start over from the note, and idle ones are deleted after a day.
`/presence` still works for clients without live editing.

**Live server.** `live_server/` is a process of its own (`uvicorn live_server.asgi:app` on `LIVE_PORT`). Its WebSocket
`/api/notes/<id>/live/ws` carries the same exchange as `POST /live` and says at once what is new (`live_server/hub.py` has
the messages and close codes); `/api/events/ws` says that some notes changed (see Custom modules). The web app's nginx sends
both there (`LIVE_UPSTREAM`), and editors ask with `POST /live` while there is no socket. `/api/health` checks its heartbeat
(`workers.live`).

**Offline edits and `base_content`.** A `PUT` (or a sync upsert) may send `base_title` / `base_content`: the
text the client last got from the server. When the note changed on the server since then, the server merges
the client's edit into the current text instead of overwriting it (or, if the client's `updated_at` is older,
dropping it), so edits made offline on one device survive changes made meanwhile elsewhere.

Different lines are merged line by line and one line word by word; where both changed the same words, both lines
are kept (`app/merge.py`, the same rules as the web app's `src/merge.js`; both run `tests/merge_cases.json`). The
base must be a text the server has: after an answer, the text that was **sent**, not the one that came back if the
note was edited again meanwhile. `sent_hashes` (a list of SHA-256 hex digests) names texts sent since the base whose
answer never arrived; if the note holds one of them, the client's text is taken as it is. A save takes the
database's write lock before it reads the note, so saves in the same moment are merged one after the other.

**Locked notes (`app/locked.py`).** A locked note is encrypted on the device: `encrypted` holds its ciphertext, `title`
and `content` are always empty. The server can't merge two edits of one, so it refuses an edit that wasn't made from what
it holds: `409` with `code: "note_conflict"` and `note` (the note as it is); the device merges the two and sends the result.
An edit names what it was made from with `base_encrypted` (the SHA-256 hex digest of the ciphertext) or, for the edit that
locks a note, `base_title` / `base_content`; `sent_hashes` works for ciphertexts too. An edit made from what the server holds
is taken even when its `updated_at` is older (its pin, labels and so on only with `base_settings`). Text from a device that hasn't heard
of a lock gets the same `409`, while a pin or label from there goes in. Locking deletes the note's readable history, its live
session and its sharing; from then on History keeps encrypted versions (`encrypted` in a version). Without a
base (earlier versions of the web app) an edit is taken as it comes and what it replaces is kept as a version.

### Public notebooks, comments

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/notebooks` | | `{notebooks: [{id, label, slug, title, description, url, note_count, published_at, updated_at}]}` |
| POST | `/api/notebooks` | `{label, title?, description?, slug?}` | 201 notebook. Without a slug the next free one made from the label (`cafe`, `cafe-2`; `notebook` when it has no Latin letters). 409 `slug_taken` for a slug you gave that is taken, or the same label again |
| PATCH | `/api/notebooks/<id>` | `{title?, description?, slug?}` | notebook |
| DELETE | `/api/notebooks/<id>` | | `{ok}` (unpublish) |
| GET | `/api/public/u/<username>` | | `{user, notebooks}` (no auth); each notebook adds `chapters`: up to 8 top-level sub-label names, naturally sorted |
| GET | `/api/public/u/<username>/<slug>` | | `{user, notebook, notes: [{id, title, excerpt, tags, updated_at}]}` (no auth) |
| GET | `/api/public/u/<username>/<slug>/notes/<note_id>` | | `{user, notebook, note: {id, title, content, tags, updated_at}}` (no auth) |
| GET | `/api/notes/<id>/comments?since=` | | `{comments, server_time}` |
| POST | `/api/notes/<id>/comments` | `{body, anchor?}` | 201 comment |
| PATCH | `/api/notes/<id>/comments/<cid>` | `{body}` (author) or `{resolved}` (owner/editor) | comment |
| DELETE | `/api/notes/<id>/comments/<cid>` | | `{ok}` (author or note owner) |
| GET | `/api/public/og/u/<username>[/<slug>[/<note_id>]]` | | `text/html` link-preview page (Open Graph / Twitter tags) for crawlers |

Public notebook notes also include `preview`: the raw Markdown cut to 10 lines / 600 characters.

In the graph, public notebooks and shared links, a note's `updated_at` is its `edited_at`.

A notebook publishes the owner's notes tagged with its label or a nested `label/...`, excluding deleted,
archived, locked and encrypted notes and templates. Of a note's labels it shows only its own label and the ones under it.
`social.public_places(user, tags)` tells which notebooks a note with these labels is in, and `social.hidden(note)` whether
something keeps it out all the same. Public endpoints allow any origin, are cached for 60 s and are limited to
`PUBLIC_MAX_PER_MINUTE` (120) requests per IP; link-preview pages use a separate `OG_MAX_PER_MINUTE` (600) bucket. Content is raw Markdown: render it sanitized.

Comment = `{id, note_id, user_id, username, display_name, body, anchor, resolved, created_at, updated_at, mine, can_edit, can_delete, can_resolve}`.
Anyone with view access can read and post; encrypted notes return 409. Deleted comments are tombstones:
`?since=` returns them with `deleted: true` and an empty body. Notes carry `comment_count` (the ones not resolved
yet) and `comment_total` (with the resolved ones), and adding, resolving, reopening or deleting a comment bumps the note in `?since`.

### Labels

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/labels/uses` | | `{notebooks: [{id, label, title, slug, url}], apps: [{id, name, labels}]}`: what else names a label |
| POST | `/api/labels/moved` | `{from, to, notebooks, apps, recursive?}` or `{undo}` | `{notebooks, apps, undo}` |

Public notebooks and AI connections limited to labels name a label too. When an AI app or a custom module renames a label
(`rename_label` in `app/services/notes.py`: whatever its case, with the labels nested under it), they go along unless other
notes had the new name already, because then the two labels become one and following would publish those notes or show them
to the app. The web app changes labels note by note, offline too, and then calls `/api/labels/moved`: `notebooks: true` and
`apps: true` say what goes along, for the label and everything nested under it. `to: null` means deleted: `notebooks: true` unpublishes
the notebook of the label (with `recursive: true` also the ones of labels nested under it), and limits stay, since an app
without a label in its limit would see every note. Sending the answer's `undo` back restores exactly that; a notebook whose
address was taken meanwhile comes back at the next free one.

### Sharing

| Method | Path | Response |
|---|---|---|
| POST | `/api/notes/<id>/share` | `{share_id, url, note}`; url is `$FRONTEND_URL/s/<share_id>` |
| DELETE | `/api/notes/<id>/share` | note |

### Version history

The server saves the previous title/content when a note's text changes, at most once per 5 minutes per note, and
always when a lot of text goes (everything, or more than 200 characters and 30%). It keeps 50 versions per note:
beyond that the one closest to its neighbours for its age goes, so versions stay close together near now and get
further apart the older they are. One from just before a lot was deleted stays longer.

Versions take edit rights (403 with view access). Someone a note is shared with sees and restores only the versions from
after they were added: what the owner took out before sharing it is not theirs to see.

| Method | Path | Response |
|---|---|---|
| GET | `/api/notes/<id>/versions` | `{versions: [{id, title, content, encrypted, created_at, size}]}` newest first; with `?brief=1` `preview` (the first 200 characters) instead of a `content` that isn't empty |
| GET | `/api/notes/<id>/versions/<vid>` | version |

The web app restores a version by saving its title and text (`PUT`); AI apps have `restore_version`.

### Clean-up of stored notes

Until December 2026 the web app's editor wrote some characters as codes, `**Agenda:&#x20;**&#x62;udget` for
`**Agenda:** budget`. `flask clean-text` counts them, `flask clean-text --apply` takes them out of all notes, templates
and marketplace templates, and `POST /api/admin/clean-text` does the same on a server without a shell (ask again while the
answer has `more: true`). Only numbers are reported, never text. `app/services/clean_text.py` changes a code only
where the editor put it and when the note reads the same without it; code blocks, formulas, addresses and HTML stay.

The old text is kept in History (`source`: `Clean-up`). `updated_at` moves on, so devices fetch the new text, `edited_at`
doesn't, and no webhooks are sent. Locked notes are left alone, and notes that someone changed or had open in the last five
minutes wait for the next run. A second run changes nothing.

### Trash

| Method | Path | Response |
|---|---|---|
| DELETE | `/api/notes/<id>/permanent` (or `?permanent=true`) | purged note. A note that isn't in Trash and has text, history or collaborators goes to Trash instead (`deleted`, not `purged`), unless `?trashed=1` says the person deleted it from Trash |
| DELETE | `/api/trash` | `{purged: n}`. Only earlier versions of the web app use it: it now names the notes it erases (`/api/notes/bulk`) |

`DELETE /api/notes/<id>` moves a note to Trash and `PUT` with `deleted: false` takes it out again.

A note that is written in while it is in Trash, on a device that hadn't heard of that, stays there with the new words. Its
`deleted_at` becomes now, so they are kept for the full `TRASH_RETENTION_DAYS`, and so does its `edited_at`: when the two
are the same, the last words went in while it was there, and the web app says so. A note that was put there with them has a
later `deleted_at`.

A purged note stays as a tombstone (`deleted: true, purged: true`) so other devices sync the removal: its id and dates.
Everything else is wiped: title and text, labels and settings, the encrypted text, versions, live editing's copy, comments,
the text and sizes of its pictures. Writes to a purged note are ignored.

### Export

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/export` | | zip: `notes/<title>.md` with YAML front matter (id, title, tags, pinned, archived, `is_template`, color, `reminder_at`, `reminder_repeat`, `created_at`, `edited_at`, `updated_at`), plus `images/`, `modules/` and `notes.json`, which says what wrote it. Locked notes are named in `left-out.txt`: the server can't read them |

The web app makes its own exports (Settings, Export notes): those can hold locked notes that are unlocked, and pictures and
files with links that work in other apps. Its import (Settings, Import notes) reads both. This one also has the files no note
uses, what custom modules keep (`modules/<id>.json`) and what the person shared in them (`modules/<id>.gallery.json`), which no
import reads back.

### Reminders (Web Push)

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/push/subscribe` | PushSubscription JSON, bare or as `{subscription}`; the endpoint must be https and public | 201 `{ok}` |
| POST | `/api/push/unsubscribe` | `{endpoint}` | `{ok}` |
| POST | `/api/reminders/act` | `{token, action: "snooze" \| "done", minutes?}`, no sign-in | `{ok, note_id, reminder_at, reminder_repeat}` |

When `reminder_at` passes, every subscription of the note's owner (or of the collaborator whose reminder it is) gets one
push with payload `{title, body, note_id, at: "<reminder_at>", url: "/note/<id>?rang=<that time in ms>", tag: "reminder-<id>",
act: "<token>", repeats: <whether it does>}`, and the note's `reminder_sent` becomes true. Changing `reminder_at` re-arms it. `body` is the note's first line that isn't its title, as
plain text; a locked note only says "Locked note". Archived notes ring too.

- Each reminder is marked as sent just before it goes out, so a second worker or a restart never sends it twice.
- Push services keep it for 48 hours for a device that is off, and it is sent as urgent so a sleeping phone shows it.
- Devices whose push service can't be reached or answers 429 or 5xx are tried again for about 2 hours (from the worker's
  memory, so not across a restart). A subscription answered with 404 or 410 is removed.
- Not rung, only marked as sent: reminders more than a day late (a note taken out of the trash), those of disabled
  accounts, and those due while Reminders is off. A new note whose reminder is from before its own `updated_at` (an
  import) starts with `reminder_sent: true`, and one that is set to a time already past (more than five minutes before
  the change, or put back there with Undo) gets it too.

**Reminders that repeat.** `reminder_repeat` holds the rule, one line in iCalendar's words, and `reminder_at` the time it
rings next:

    FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;DTSTART=20261228T090000;TZID=Asia/Singapore

- `FREQ` is `DAILY`, `WEEKLY`, `MONTHLY` or `YEARLY`, `INTERVAL` 1 to 99, and `BYDAY` comes with `WEEKLY` only. `DTSTART` is
  where it counts from and the time of day, on the clocks of `TZID`: 09:00 stays 09:00 when summer time begins. In a month
  without its day it rings on the last (`app/repeat.py`; the web app has the same in `src/repeat.js`, and both are held to
  `tests/repeat_cases.json`). Anything else is refused with 400.
- When it rings, `reminder_at` goes on to the next of its times after now, in the same step that claims the ring, and
  `reminder_sent` stays false. So it rings once for each time, and once after the server was off, for the last time it missed (if
  that was within a day).
- Where one that rings once would only be marked as sent (above), it goes on to its next time without a sound, also in Trash:
  a note taken out of there rings at the next time.
- Setting `reminder_at` moves the next ring only (a snooze); the rule stays. `reminder_at: null` ends both. A snooze that was
  made offline and arrives after its time still rings, unless the rule has rung since.

**Snooze and Done.** `act` in the push payload lets the web app's service worker answer a notification while the app is
closed (`app/reminder_actions.py`). It is signed, says which time of which person's reminder it is for, allows nothing else,
and is good for 3 days or until they sign out everywhere. `snooze` moves the next ring to `minutes` from now (5 to 10080, 60
when left out). `done` clears a reminder that rings once; one that repeats has gone on by itself. A reminder that was moved,
snoozed or removed since answers 409 `reminder_moved`, so the second of two devices changes nothing. The others: 401
`token_expired`, 403 (the account, or `module_disabled`), 404 (deleted, or in Trash) and 429 (`PUBLIC_MAX_PER_MINUTE`).

### Images

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/uploads` | multipart, field `file` (jpeg/png/gif/webp or sound, max `MAX_UPLOAD_MB`, 25; 413 over quota) | 201 `{id, kind, url, filename, original_name, mime_type, size, width, height, created_at, orphaned_at}` |
| GET | `/api/uploads` | | `{images: [...]}` for the current user, newest first |
| GET | `/api/uploads?uses=1` | | The same list for the Storage page, and `{storage_used, storage_quota, unused_files_days}` |
| POST | `/api/uploads/delete` | `{ids}` (at most 1,000) | `{deleted: [ids], storage_used}`; ids that aren't there are skipped |

`orphaned_at`: since when nothing has used the file, or null (see [Unused files](#unused-files)). With `?uses=1` each file
has `used_in`, the places the person can be told about, and `delete_on`, the day an unused one will be deleted (null when
it won't be). A place has a `type`: `note`, `comment` (on a note) or `history` (only a note's old versions still have it),
with the note's `id`, `title`, `trashed` and `shared` (others can open it too: shared, by link or in a public notebook);
`template` with `id`, `title` and `mine`; `module` with the custom module's `id` (what it keeps, or its gallery); `other` for something of somebody
else's. Locked notes aren't in it: the app looks through those itself. Deleting is for good and doesn't ask: the app does
that.

`url` is absolute, e.g. `https://notes-api.cat2.link/uploads/<uuid>.png`; embed it in markdown as `![alt](url)`.
Pictures also have `thumb_url` (`url?w=320`) and `preview_url` (`url?w=960`), `null` for the rest: resized WebP copies
for lists and previews. They are made on upload (older images by the slow worker, or on first request) and
stored in `UPLOAD_FOLDER/thumbs/`; when resizing wouldn't help (small, animated or already compact images) or the
picture has over 50 million pixels, the same URL serves the original. Any `/uploads/<file>` URL works with `?w=`, so the
app can add it to image URLs inside note Markdown too. Thumbnails aren't backed up or counted towards quotas: they can
always be rebuilt.
Image URLs are public (unguessable names) so `<img>` tags work without auth headers.

**What a file is taken for** is decided by its content, and `kind` says how apps show it: `image`, `audio` or `file`.

- A picture is jpeg, png, gif or webp. A phone photo with a depth map or HDR picture behind it (MPO) counts as a JPEG.
- Sound, for voice notes: webm, ogg, m4a/mp4, mp3, aac, wav.
- **Attachments.** `POST /api/uploads?kind=file` accepts any file (PDF, documents, videos, archives...) with
  `kind: "file"`; avif and bmp count as pictures there too. Only a file that is sound and has the name of one (`.mp3`,
  `.m4a`, `.webm`...) is `audio`: a video starts like a sound file, and keeps its picture this way. HEIC, TIFF and text in
  UTF-16 are files as well; a TIFF still gets a thumbnail and its text read.

All count towards the quota. Only pictures, sound and PDFs of the types in `INLINE_TYPES` (`app/uploads.py`) open on this
server's address; other files, SVG and HTML among them, always download with their original name
(`Content-Disposition: attachment`, `CSP: sandbox`), and names that claim a media or script type are stored as `.bin`. Add
`?download=1` to any upload URL to download it. A file keeps the type it was stored with: a video that an earlier version
took for sound stays in the sound player, and `?download=1` gives it back under its own name.

Upload URLs send `Access-Control-Allow-Origin: *` with `Content-Length`, `Accept-Ranges` and `Content-Range` exposed.
Browsers keep a file for a year, Cloudflare for a day, after which a deleted one is gone there too. The app links
attachments as `[📎 name](url "attachment 1.2 MB")`.

### Admin (requires `is_admin`)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/admin/users` | | `{users: [...]}` |
| POST | `/api/admin/users` | `{username, password, display_name?, is_admin?, is_active?, storage_quota?}` | 201 user |
| GET | `/api/admin/users/<id>` | | user |
| PATCH | `/api/admin/users/<id>` | `{username?, display_name?, password?, is_admin?, is_active?, storage_quota?}` | user |
| DELETE | `/api/admin/users/<id>` | | `{ok: true}` (deletes their notes and images) |
| GET | `/api/admin/activity?limit=20&offset=0` | | `{activity: [{type, username, at, detail}], total, limit, offset, has_more}` |
| GET | `/api/admin/stats` | | `{users_total, users_admin, users_disabled, users_active_7d, notes_total, notes_archived, notes_in_trash, notes_shared, uploads_total, storage_used_total, signups_by_day, notes_by_day, recent_activity}` |
| POST | `/api/admin/clean-text` | `{apply?}` | `{notes, codes, changed, more, skipped: {in_use, locked, erased, failed}}`: counts the notes with character codes the editor used to write, and takes them out with `apply: true` (see "Clean-up of stored notes") |

`*_by_day` are 30 entries of `{date, count}`; `recent_activity` is the latest 20 `{type, username, at, detail}`
with types `signup`, `note_created`, `note_deleted`, `upload`, `template_published`. Note titles and file names
are never shown (`detail` is "Note created", "Note moved to trash" or "File uploaded"); template titles are public.

The last active admin cannot be demoted, disabled or deleted, and admins cannot delete themselves.
`storage_quota` is in bytes (`null` = unlimited); `storage_quota_mb` is also accepted.
Disabling a user (`is_active: false`) blocks login and makes their existing tokens return 403.


## MCP server (AI apps)

A third supervised process, `uvicorn mcp_server.asgi:app` on `MCP_PORT` (8001), serves the
[Model Context Protocol](https://modelcontextprotocol.io) at `https://notes-mcp.cat2.link/mcp` so Claude and
other AI apps can search, read and edit a user's notes. It uses the official MCP Python SDK (stateless
Streamable HTTP, JSON responses; answers both 2026-07-28 and 2025-11-25 clients) and shares this app's models,
`app/services/` functions and SQLite database. `/api/health` also checks its heartbeat (`workers.mcp`).
Coolify sends both domains to port 5000, so `app/mcp_proxy.py` forwards any request whose Host is the
`MCP_RESOURCE_URL` host on to uvicorn inside the container. Only `POST` is answered there: the server never has news to
send, so `GET` gets 405 and `subscriptions/listen` "method not found", and no app can keep one of gunicorn's threads busy
with an open stream. Request bodies may have 16 MB (413), and over 64 KB they are only passed on with a valid token
(401 otherwise, so an app whose token ran out gets a new one).

**Sign-in.** This API is the OAuth 2.1 authorization server (`app/oauth.py`): metadata at
`/.well-known/oauth-authorization-server`, `/oauth/authorize` (sends the browser to the PWA's consent page at
`/oauth/authorize`), `/oauth/token` (PKCE S256 only, rotating refresh tokens with a short retry grace window),
`/oauth/register` (DCR) and `/oauth/revoke`. Client ID Metadata Documents are supported: fetched through
`app/safe_http.py` (public https addresses, no redirects, 64 KB, 5 seconds in all, two at a time per process), and an
address that failed isn't asked again for a minute. Personal access tokens (`ntp_...`) are made in Settings and sent as
`Authorization: Bearer`. MCP tokens only work on the MCP server, and app JWTs never do.

**Scopes.** `notes:read` (always), `notes:write`, `notes:trash`, `notes:share`, plus `offline_access`. There
is no tool for permanent deletion, emptying the trash, lock/unlock, account or admin actions. Publishing a
notebook or a marketplace template needs `notes:share`, and so does everything else that puts a note where anyone can read
it (see Public notes). Locked notes are never readable, not even their title. Every AI edit saves a
version first (`note_versions.source` names the app), and old versions are for the same people as in the app (see
Version history). Trash, label renames, version restores, sharing,
comment deletion, bulk changes and publishing return a preview plus a `confirm_token` that must be sent back
after the user agrees. The preview makes every check first (does that user exist, is the notebook's address free), so
nobody agrees to something that then fails. A token works once, for 5 minutes, and only for the notes that were shown:
when a bulk change, a rename or publishing would by then do something else, or a template's text has changed, a new preview
comes back.

**Public notes.** `mcp_server/public.py` knows when a tool puts a note under a label that is a public notebook, or takes
one that is there out of the archive, the templates or the trash:

- Without `notes:share` that is refused, by `create_note`, `set_note_properties`, `update_notes_matching`, `rename_label`,
  `install_template` and `restore_from_trash`, and nothing is changed. A public label is refused for a note that is
  archived or a template as well: it would be public the day the user takes it out. Notes that have the label already can
  still be edited and organised. Taking a note off a public page (archive, trash, template, labels) is allowed, but such a
  connection can't put it back, so the answer says that only the user can undo it (`one_way`).
- With it, `set_note_properties`, `update_notes_matching` and `rename_label` say in a preview which notes anyone will be
  able to read, and where. `set_note_properties` asks for confirmation only then.
- The answer always says it: "This note is now public at <address>." Edits to the text of a public note say "(this note is
  public)".

**Renames.** `rename_label` says on how many notes a label is, whether the new one exists already (the two are merged then,
which can't be undone), which public notebooks and AI connections go along, how many notes leave a public notebook, and
which other connections will see more or fewer notes (`public.py: rename_effects`, `services/notes.py: plan_rename`,
`label_uses.py`). A connection limited to some labels can only rename a label under them to another one under them.

**Tools.** Read: `search_notes`, `list_notes`, `get_note`, `get_notes` (up to 20), `find_note` (by title),
`list_labels` (each with the notes of labels nested under it), `get_backlinks`, `note_links`, `graph_overview`, `agenda` (what is overdue, then reminders, tasks and
edited notes of some days), `list_tasks` (checklist items across notes, grouped like the Tasks page, without archived
notes; parser in `app/tasks.py`), `list_reminders`, `list_versions`, `get_version`, `list_comments`, `list_templates`,
`list_trash`, `list_notebooks`, `browse_marketplace`, `get_marketplace_template`. Write: `create_note`,
`append_to_note`, `replace_in_note`, `update_note`, `update_task` (tick or date one checklist item),
`set_note_properties` (up to 20 ids, all or none), `update_notes_matching` (by query/label, up to 200),
`set_reminder`, `rename_label`, `add_comment`, `resolve_comment`, `delete_comment`, `restore_version`,
`restore_from_trash`, `upload_image`, `install_template`. Trash: `trash_note`. Share: `share_note`, `unshare_note`,
`publish_notebook`, `update_notebook`, `unpublish_notebook`, `publish_template`. Prompts: summarise a label, weekly
review, daily plan, checklist from a note, meeting notes from a template, tidy my labels, draft a notebook chapter.
Wherever a tool names a reminder that repeats it says how in words (`app/repeat_words.py`), and `agenda` and `list_reminders`
give its times in the days asked for (up to 10 a note, then "and so on").

What the tools keep to, so that an AI app never works from half an answer or a guess:

- An argument a tool doesn't have is refused with the names it does have (the MCP SDK would drop it); names starting
  with `_` are ignored, and so is anything sent to a tool without arguments. `tests/test_mcp_tools.py` calls every
  tool with wrong arguments, so a new tool needs a line there.
- An answer that leaves something out says how much, and how to get it: `cursor` for lists, `offset` for long texts.
- Notes doesn't know the user's time zone. A reminder without a UTC offset is refused. `set_reminder` with `repeat` (`daily`,
  `weekdays`, `weekly`, `monthly`, `yearly`, or `FREQ=...;INTERVAL=...;BYDAY=...`) needs `time_zone` by name, since a repeating
  one keeps to those clocks; without `repeat` it moves only the next time of one that repeats, and says so. `agenda` and `list_reminders`
  take the days from `time_zone` ("Europe/Berlin", right also when the clocks change in between) or else from the
  offset of `start` or `end`, and `agenda` and `list_tasks` take the user's date as `today`.
- `update_task` doesn't guess between items that read the same: when `line` doesn't settle it, it asks, naming their
  lines and what differs. It says so when there was nothing to change.
- Dates people see ("edited") are `edited_at`; `updated_at` is only the version `update_note` asks for.
- Colours are the app's seven note colours; other common names go to the nearest one and the answer says so.
- `get_note` tells the owner who can see the note, and adds the text recognised in its pictures (marked as not part of
  the note).

**Label limits.** A connection (OAuth app or access token) can be limited to some labels
(`mcp_grants.label_limit`). It then only sees notes carrying one of those labels or a label nested under one;
other notes answer "not found", and an edit that would remove the last one is refused. A new note without one of them gets
the first that isn't a public notebook, and the answer says so; when all of them are public, the app has to name one. On a note someone shared, the connected person's own labels decide. A limit that can't be read any more
(`label_limit` is `[]` then) lets it see nothing. The consent page asks for the limit before the app gets its
first token, filled in with what the app had when it was last connected (an app that registers anew each time is
recognised by its name and redirect address).

**Limits.** Per-minute call limits are counted in memory in the MCP process; change limits are checked against
`mcp_audit` (indexed by grant and time) while holding a per-connection lock, so parallel calls can't slip past.
Each audit row records `duration_ms`.

**Users and admins.** Each user turns on "Allow AI apps" (the AI apps module, see Feature modules); changing the password or
signing out everywhere disconnects AI apps. Every tool call that reaches a tool is logged in `mcp_audit` (one with
arguments the tool doesn't know, or from a connection that has ended, doesn't): ids (the first 50 notes) and counts, never
a title, text, label or username. The web app looks the titles up from the ids, so nothing is left of a note that is gone.
An error is logged as it is said; one that quotes something is a `Refused` (`mcp_server/guard.py`), with a neutral reason
for the log. The server's own log has the same reason; the MCP SDK's line with the whole message is switched off (`app.py`).
`tests/test_mcp_private.py` calls every tool with a marker word and looks for it in both. The web app
translates some of the reasons (`REASONS` in its `aiActivity.js`), so keep their words the same on both sides.

| Endpoint | Purpose |
|---|---|
| `GET/PUT /api/mcp/settings` | `{enabled, views_enabled}` switches, server URL, scopes; `views_available` says if cards are on for this account |
| `GET /api/mcp/apps` | Connected OAuth apps |
| `GET /api/mcp/grants/<id>/activity` | Last 50 calls for one app or token |
| `PATCH /api/mcp/grants/<id>` | `{label_limit: ["work", ...] | null, name, views_enabled}`: limit an app or token to some labels (1 to 20; `null`: every note), or rename it |
| `DELETE /api/mcp/grants/<id>` | Disconnect an app or revoke a token |
| `GET/POST /api/mcp/tokens` | List / create personal access tokens (`{name, scopes, days: 30|90|365, label_limit?}`; the token is shown once). Apps and tokens include `label_limit`. |
| `GET /api/oauth/request`, `POST /api/oauth/consent` | Used by the consent page: what the app asks for, with the switches (`default`) and `label_limit` as they were when it was last connected; the answer is `{request, approve, scopes, enable_ai, label_limit?}` (without `label_limit` the connection keeps the one it has) |
| `GET/PUT /api/admin/mcp` | Usage overview and the global switch; also `errors_24h`, `limited_24h`, `denied_24h`, `tools_24h` (`[{tool, calls, errors, avg_ms, max_ms}]`) and `recent_errors` (last 20), `cards` (mode, bundle hash and size, 7-day shown/actions/errors); PUT accepts `cards_mode`: `off`, `admins` or `everyone` |
| `DELETE /api/admin/users/<id>/mcp` | Disconnect all of a user's AI apps (`?disable=true` also turns their switch off) |

**Interactive cards (MCP Apps).** In apps that support the MCP Apps extension (`io.modelcontextprotocol/ui`),
note and list tools (`get_note`, `get_notes`, `find_note`, `search_notes`, `list_notes`, `create_note`,
`append_to_note`, `replace_in_note`, `update_note`), `list_tasks` and the date tools (`agenda`, `list_reminders`,
`set_reminder`) also return `structuredContent` that a small card app renders: the note with its changed lines
highlighted and tickable checklists; a list of notes that opens in place; tasks grouped by due date with tick and
undo, due-date picks and quick add to the "Tasks" note; or an agenda with a week strip (a day the answer didn't cover is
loaded when it is chosen), reminders you can move or clear (one that repeats is there on each of its days, up to 31; the next
can be moved), tasks due and notes edited each day, and what is overdue above
today (the oldest 30 reminders and 30 tasks, like in the text; `more_late` says how many more there are). `[[Links]]` in a note open the other note in the same card: the
payload's `links` gives `{what stands in the link: note id}` for the notes this connection may open, never for a
locked one, and a link without an id is plain text. Notes carry `edited_at` (shown as "Edited ...") beside
`updated_at` (the version, for conflict checks). Days and times are in the device's own time zone, like in the web
app. Light or dark is the chat app's theme when it says one, else the device's. AI apps may show cards in a
frame that allows scripts but no forms, so cards don't use `<form>`.
The card app lives in `mcp_server/ui` (Preact, built to one HTML file by `npm run build`, 60 KB gzip
budget; the Dockerfile builds it; without `dist/app.html` cards stay off and tools answer with text only) and is served as one `ui://notes/app-<hash>.html` resource whose CSP allows
images from `MCP_UI_IMAGE_ORIGIN` only. Cards call app-only tools, hidden from the model:
`ui_open_note`, `ui_list_notes`, `ui_toggle_task`, `ui_set_task_due`, `ui_add_task`, `ui_agenda` and
`ui_set_reminder`; they go through the same scopes, limits and audit log
(`mcp_audit.view`, and `from_card` in activity). Who gets cards: the env switch, the admin mode (default
`admins`), the user's `users.mcp_views_enabled` and each connection's `mcp_grants.views_enabled`. Whether an
app can show cards is read from its `initialize` request and kept on the grant (`ui_capable`, plus
`client_name`/`client_version`), since the server is stateless. People without cards see no card links in
`tools/list` and get plain text as before.

To add a card: build a payload in `mcp_server/views.py`, return it with `card_result(call, text, payload)`
from a tool registered with `card=True`, and add a component to `mcp_server/ui/src/cards/index.js`. To try
cards locally, open `mcp_server/ui/dev/host.html` (a tiny MCP Apps host) or run `node dev/preview.mjs` for
Playwright screenshots (`BROWSER=chromium|firefox|webkit`: cards must work in all three engines). `npm run check`
clicks through the built cards against a made-up server in all three engines (or the one in `BROWSER`): adding tasks,
quick ticks, links, bold in Japanese and Chinese text, reminders, overdue items, time zones, themes.
`npm run check-tokens` checks colours still match the web app.

Connect from Claude: Settings > Connectors > Add custom connector, URL `https://notes-mcp.cat2.link/mcp`.
From Claude Code: `claude mcp add --transport http notes https://notes-mcp.cat2.link/mcp` (OAuth), or add
`--header "Authorization: Bearer ntp_..."`.


## Label preferences

Pinned labels, label colours, the label sort order and labels without a note follow the user across devices.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/me/label-prefs?extra=1` | | `{pinned: [label, ...], colors: {"lowercased/full path": colour}, sort: "az"|"used"|"recent", extra: [label, ...]}` |
| PUT | `/api/me/label-prefs` | the whole object (missing keys reset to defaults, except `extra`, which stays) | the saved object |

Colours are one of red, orange, amber, green, teal, blue, purple, pink, grey. Pins are de-duplicated ignoring
case; at most 500 pins and colours in all. `extra` holds labels that aren't on a note yet, at most 500; web apps from before
Dec 2026 keep those on the device. They would send an outdated list back, so it is only in the answer with `?extra=1`.
Renaming a label with the MCP `rename_label` tool or in a custom module moves its pin, colour and empty labels, and those of
nested labels, along with it (the web app does that itself). Public notebook and public note responses include `label_colors` for the notebook's label
and labels nested under it.


## Appearance

What is chosen in Settings > Appearance follows the user across devices: the accent colour, the background, the fonts, the line
spacing. (The theme and the text size belong to a device and never come here.) It is `appearance` of the user in
`GET /api/auth/me` and sign-in, so the app needs no request of its own for it: `{at, look}`, or null when nothing was ever chosen.

| Method | Path | Body | Response |
|---|---|---|---|
| PUT | `/api/me/appearance` | `{at, look, changed?}` | `{at, look}`: what is stored now |

`at` is when it was changed on the device, in milliseconds; a time in the future is clamped to the server's. The newer change wins:
an older one (or an equally old one) is not stored, and the answer is the newer one. `changed` names the fields that were chosen on
this device since it last heard from the server; the others stay as they are stored, as another device may have changed them a
moment ago. Without `changed` all of `look` replaces what is stored. **Always replace the device's own, `at` included, with the
answer.** `look` holds only what differs from the default, so `{}` is a reset (with its own `at`,
so that other devices follow):

| Field | Value |
|---|---|
| `accent` | the name of a colour, or `#rrggbb` |
| `tinted`, `black` | `true` or `false` |
| `font`, `noteFont`, `spacing` | a name |

Names are short slugs (`a-z`, `0-9`, `-`, up to 32 characters). The server doesn't know which there are, so a new font or colour needs
no new server. Fields it doesn't know, from a newer app, are kept when they are a name, a number or a boolean. At most 24 fields and
1000 characters in all; anything else is refused with 400.


## Feature modules

Some features can be switched on or off: Tasks, Calendar, Reminders, Graph, Templates, the Template marketplace
(which needs Templates), Public notebooks, Comments, Locked notes, File attachments, Voice notes and drawing
(`media`), Diagrams, Maths, Live editing and AI apps. Every built-in module is in `ALL_MODULES`, and every MCP tool belongs to a module or to `CORE_TOOLS` (a test checks). The ids match the web app's `src/modules/<id>/` folders; the list lives in `app/modules/__init__.py`. The admin
sets a policy per module and each user chooses within it:

| Policy | Means |
|---|---|
| `default_on` (default) | on until the user turns it off |
| `available` | off until the user turns it on |
| `always_on` | on for everyone; users can't turn it off |
| `off` | off for everyone; users can't turn it on |

A module is also off while a module it requires is off. `GET /api/auth/me` (and sign-in) include
`modules: [{id, enabled, locked, reason}]`, where `reason` is `admin_off`, `admin_on`, `requires:<id>` or null.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/modules` | | the `modules` list |
| PUT | `/api/modules/<id>` | `{enabled: bool}` | the `modules` list. 403 when the admin's policy decides, 409 when it needs a module the admin turned off. Turning a module on also turns on modules it requires. |
| GET | `/api/admin/modules` | | `[{id, name, policy, default_policy, requires, users_on, users_total}]` |
| PUT | `/api/admin/modules/<id>` | `{policy}` | the admin list |

Turning a module off never deletes data; it hides the feature in the apps and refuses its API with 403
`{code: "module_disabled", module, reason}` (`/api/marketplace…` for the marketplace, `/api/push/subscribe` for Reminders, `/api/notebooks…` for Public
notebooks, `/api/notes/<id>/comments…` for Comments, `POST /api/uploads?kind=file` for File attachments and audio
uploads for Voice notes). Diagrams and Maths have nothing to refuse on the server: notes are text, and the apps show a
diagram or formula as its source while the module is off. Public notebook pages (`/api/public/u/…`, OG pages) follow
the owner's switch and answer 404 while it is off. Reminders that fall due while Reminders is off are skipped (no push),
not saved up. Locked notes off only hides locking new notes in the app; existing locked notes still open.
Live editing on a note follows the note owner's switch: while it is off, `POST /api/notes/<id>/live` answers 403
(without the `module_disabled` code, since it isn't the caller's own module) and the live server closes open sockets
with 4403; everyone's edits then merge through ordinary sync. A collaborator's own switch only covers their own notes.
AI apps (`ai`) is the old "Allow AI apps" setting: its default policy is `available` (off until the person allows AI
apps or connects an app), the admin's server-wide AI switch is its `off` policy, and `user.mcp_enabled` is now a
property over the person's choice. Migration `c5e1a7d3f9b0` copied the old values (`users.mcp_enabled`, the
`mcp_enabled` app setting) and dropped them. Interactive cards keep their own switches inside it.
For AI apps, the module's MCP tools disappear from the tool list and refuse calls (audited as `denied`), prompts that
need the module (`PROMPT_MODULE` in `mcp_server/tools.py`) aren't offered, `agenda`
leaves out tasks while Tasks is off and reminders while Reminders is off, `set_reminder` shows no agenda card while
Calendar is off, `set_note_properties` refuses `is_template` while Templates is off, and `create_note` refuses `template_id` while Templates is off
and `reminder_at` while Reminders is off. Templates
themselves are ordinary notes, so they keep syncing.

### Custom modules

Admins install modules made outside the app from a zip (`app/modules/custom`): `POST /api/admin/modules/packages`
(multipart `file`, and optionally `for` and `sure`), `POST /api/admin/modules/packages/<id>/undo` (back to the version before
the last update, whose files go at once, also for pages that are open in it; installing the older zip again keeps them) and `DELETE /api/admin/modules/packages/<id>` (files, policy, choices, saved data and gallery). The zip holds `module.json` (id, name, version,
`hostApi`, entry, icon, permissions, optionalPermissions, slots, network, webhook; see the module's docstring) and static files; paths, links, file
types, file count and unpacked size are checked (422 with a sentence for the admin), and nothing in it runs on the server.
Files go to `MODULES_DIR/<id>/<version>/` (default `DATA_DIR/modules`) and the version before the newest is kept. If an installed
version's files are missing, it has no `base`, Admin lists it with `files_missing`, and installing the same zip again
brings the files back with everything else as it was.
A package that may not be the one the admin means installs nothing until the same request comes with `sure=1`. Without it the
answer is 409 `{"error", "code", "name", "version", "installed"}`: `other_module` (the zip holds another module than `for`,
the id of the one being updated), `older` (than the version that runs) or `same_version` (as the one that runs; this one then
takes its place, and data, choices and the version before stay). `name` and `version` are the zip's, `installed` is the
version that runs of the module in the zip, or null. With `older` and `same_version` come the module's `id` and what `runs`
(`{"version", "name", "permissions"}`), whose name may be another one. A name with translations comes with its `name_localized`.

A custom module is switched like a built-in one and starts `off`. `/api/auth/me` lists it with a `custom` object (name,
version, `base` URL, entry, permissions, `optional`, slots, network); Admin lists size, installer and `can_undo` too. Slots say where
the web app shows it: `page`, `codeblock` (one fenced `language`, with an optional `title` and `template` for new
blocks), `panel` and `note_action` (with a `title`); `settings` and `command` are accepted and not shown yet.
`name`, `summary` and a slot's `title` and `template` may have translations next to them (`name_localized`:
`{"ja": "...", "zh-Hant": "..."}`, and so on); all of them are sent, and the web app shows the one in its language.

`app/modules/custom/ext_host.py` serves the files on their own origin, `MODULES_EXT_ORIGIN` (production
`https://notes-ext.cat2.link`, one more domain of this app): `/<id>/<version>/<stamp>/<file>`. The stamp is the start of the
zip's SHA-256, so a repaired package with the same version number has addresses of its own, and files may be kept for good
(`immutable`). Other addresses of an installed version (an old stamp, or none, from a page that is still open) get the files
that are there now, with `no-store`. A version installed before addresses had a stamp has none in its folder's `module.json`
and stays at `/<id>/<version>/`; server versions from before that serve every folder there, so going back is safe. Each page
has a CSP that allows only that module's own path, its declared `network` hosts and pictures under `PUBLIC_URL`'s `/uploads/`,
WebAssembly and workers from a `blob:` (not `eval`; a module that has or may ask for the `packages` permission may run scripts from a `blob:` too),
`frame-ancestors` = the web app (`FRONTEND_URL` and the https `CORS_ORIGINS`), `nosniff`,
`Access-Control-Allow-Origin: *` (the app frames modules without an origin, so their own scripts load cross-origin), no
cookies. That keeps a module's mistakes in, not one that means harm: a module that may read notes can still pass them on
(over WebRTC for one; the policy's `webrtc 'block'` does nothing in today's browsers), so install only trusted ones.
`module.json`, unknown paths and the API answer 404 on that host. Unset, packages install but aren't served.

Modules never hold the person's token. They ask the app (postMessage), and the app forwards to
`POST /api/ext/<id>/rpc` `{"method", "params"}` (`app/modules/custom/rpc.py`): `notes.list`, `notes.get`,
`notes.create`, `notes.update` (optional `updated_at` check, 409 `conflict`), `labels.list`, and since host API 2
(`HOST_APIS`) `notes.updateMany` (labels, colour, pin, archive and reminder of up to 200 notes in one save), `labels.rename`
and `nested` in `notes.list` (a label with the ones under it). Lists carry an excerpt, checklist counts, the next due date,
the reminder (while Reminders is on) and the first picture instead of the text, and leave note templates out unless the module
sends `templates: true`. How a note is organised is each person's
own, so that can change on notes shared to view as well. The server refuses with 403
`consent_needed` until the person agreed, `not_declared` for permissions the manifest didn't list, `module_disabled` when
it is off, `locked` for locked notes, and 429 past `MODULE_CALLS_PER_MINUTE` (240, counted in each web process, so twice that
with the usual two), `MODULE_WRITES_PER_MINUTE` (30) and `MODULE_WRITES_PER_DAY` (1000; both counted in the database). Calls are logged in `module_audit` (ids and counts, kept `MCP_AUDIT_RETENTION_DAYS`);
`GET /api/admin/modules/<id>/audit` returns the newest 200, a 7-day summary and `kept_days` (Admin › Features ›
Activity). Text changes save a version named "<module> (module)". When a note has more than `MAX_VERSIONS_PER_NOTE`, the ones
after the first of an app's changes in a row go first, so a module or AI app that saves often doesn't push out what people
wrote.

People agree with `POST /api/modules/<id>/consent` `{"allow": true, "permissions": [...]}`: what the question on their
screen listed, and only that is kept (`custom.granted` in `/me`). They are asked for `custom.permissions`: the ones in the
manifest, where the webhook's notes go, and `network:<host>` for each host, so a version that adds a host asks again. If
the module wants more than was listed (it was updated while they read), nothing is kept and the answer is 409
`consent_changed` with the fresh `modules`; web apps from before that send no `permissions`, and get it only when the last
update changed what is asked. `{"allow": false}` takes it all back.

What a module lists in `optionalPermissions` (any but `webhooks`, and no hosts; `custom.optional` in `/me`) isn't in that question:
it runs without them and asks when someone wants the part that needs one. The same address takes that answer:
`{"allow": true, "optional": [...]}` adds them to what was allowed, `{"allow": false, "optional": [...]}` takes just these back.
`consent_changed` comes when the version that runs now doesn't list one of them, or needs a yes to something else first. A yes to
what an update asks for keeps the optional ones it still lists; one that an update makes necessary is only asked of people who
hadn't allowed it.

**Saved data** (`storage.py`, permission `storage`): `storage.get`, `storage.list`, `storage.set` and `storage.delete` keep
small JSON values by key in `module_data`, per person and module: 1,000 keys and `MODULE_STORAGE_KB` (1024) in all, then
413 `storage_full` with `used` and `limit`. `storage.set` with the `updated_at` of what was read (or `null` for nothing) answers
409 `conflict`, with the `value` and `updated_at` of now, when another device kept something there since. The data stays while the module is off, goes along in the person's export
(`modules/<id>.json`) and is deleted by the person (`DELETE /api/modules/<id>/data`) or with the module. The module lists
show how much there is (`saved`).

**Pictures** (permission `uploads`): `POST /api/ext/<id>/uploads` (multipart, `file`) adds a PNG, JPEG, GIF or WebP to the
person's files and answers `{"result": {"id", "url", "width", "height", "size", "mime_type"}}`; anything else is 415
`not_a_picture`, a full quota 413 `quota_full`, and more than `MAX_UPLOAD_MB` 413 `too_big`. Uploads have the same limits a
minute and a day as changes to notes, counted on their own; the one a minute in each web process as well, for many at once. The module keeps the `url` in its saved data: that counts as a use, so the nightly clean-up leaves the
file alone, and Settings › Storage names the module. What it no longer keeps goes like any unused file.

**Packages** (permission `packages`, for a module that makes modules): `POST /api/ext/<id>/packages` (multipart, `file`) reads a
zip as an install does, keeps nothing and answers what it is: `{"result": {"id", "name", "version", "icon", "permissions",
"optional", "slots", "files", "size", "installed", "code", "asked"}}`. `installed` is what runs here of that module, `{"version", "name",
"permissions"}` or null, `code` what installing it would ask about (`older`, `same_version`), and `asked` what the person asked
for of that module before (below), or null. What is wrong with it is a 422
`bad_package` with a sentence. The web app shows this in a window of its own, in which the person saves the zip or, as an
admin, installs it with the usual request: a module can do neither by itself. The pages of such a module may also run scripts
from a `blob:`, to try what is being made in a frame inside the page, which has no origin and keeps to the same CSP.

**Asking an admin** (`asked.py`): who is no admin sends the zip on, with a few `words` (up to 300 characters), and it waits in
`MODULES_DIR/_asked/` until an admin installs or declines it. `module_asks` has one row per person and module. Asking again puts
one with a new id in the place of the old one, so an admin never installs something else than what they looked at: the old id is
404 `gone` then. Up to `MODULE_ASKS_PER_PERSON` (5) of one person wait, and with more than one these have
`MODULE_ASKED_MB_PER_PERSON` (15) together (409 `too_many_asked`), and all zips that wait have
`MODULE_ASKED_MB` (50) in all (409 `asked_full`); a version that isn't newer than the one that runs is 409 `older` or
`same_version`. The same zip installed any other way answers the request too. Zips are deleted once it is decided, rows 90 days
after that. Waiting zips are in the backups.
`/api/auth/me` and signing in have the person's own ones, `"asked": [{"ask", "id", "name", "version", "state", "answer",
"asked_at", "decided_at", "seen"}]` (`ask` is the request, `id` the module; `state` is `waiting`, `installed` or `declined`; the
newest 20, left out when there are none), and for admins `asks_waiting`, how many wait (left out when none do). The module that
offered it reads how they stand with `packages.asked`.

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/api/ext/<id>/packages/ask` | multipart: `file`, `words` | `{"result": {"asked": ...}}`; what is wrong with the zip is a 422 `bad_package` |
| DELETE | `/api/module-asks/<ask>` | | `{"asked": [...]}`: takes back one that waits, or a decided one off the list |
| POST | `/api/module-asks/seen` | `{"asks": ["<ask>", ...]}` | `{"asked": [...]}`: the person was told how these were decided |
| GET | `/api/admin/module-asks` | | `{"asked": [...]}`: the ones that wait, oldest first, each with `ask`, `by` (`{"id", "name"}`), `via`, `words`, `asked_at`, `file` (false when the zip is missing) and what the offer said about the zip |
| POST | `/api/admin/module-asks/<ask>/install` | `{"sure"?, "on"?}` | 201 `{"installed", "modules", "asked"}`; 409 as for installing a zip, until `sure`; 410 `no_file`. `on`: switched on for the person who asked, and `available` when it was off for everyone |
| POST | `/api/admin/module-asks/<ask>/decline` | `{"answer"?}` | `{"asked": [...]}` |

**Trying one without installing it** (`tries.py`): `POST /api/admin/module-tries`, with the zip (multipart `file`) or
`{"asked": "<ask>"}`, unpacks it to `MODULES_DIR/_try/<token>/` and answers 201 `{"info": {...}}`, what `custom` in the modules list
has about an installed one, and its `id`. The web app opens it from `base` with made-up notes; nothing it does reaches the
server. The token comes from the zip and `SECRET_KEY`, so the same zip has the same address and nobody can guess it. Its pages have
the policy of a module, without the hosts that it asks for and the pictures in Notes, and with `sandbox`, so that they have no
origin in a tab of their own either. A folder goes 2 hours after someone last started a try, or when 10 newer ones are there.
Backups leave them out.

**Gallery** (`gallery.py`, permission `gallery`): what people share in a module for others on this server to take a copy of, in
`module_gallery`. Only that module's calls see it, and the server never looks into `card` (up to 6 KB, what the module draws
it from in a list) and `content` (up to 300 KB, the thing itself): both are the module's own JSON.

- `gallery.list` `{kind?, query?, mine?, sort?: "popular"|"new", limit? (24, up to 60), offset?}` → `{items, total}`, without
  the content. Every word of `query` has to be in a title or a description, in whichever language. `gallery.get` `{id}` →
  `{item}` with its content, `gallery.take` `{id}` → `{takes}` (one's own isn't counted), `gallery.remove` `{id}` for one's own.
  When an admin hid that, its content goes, and its title, description and reports stay for admins: shared again under its key, it is
  still hidden.
- An item has `id`, `kind` (the module's own word), `title`, `description`, both `_localized` if they are, `languages`, `card`,
  `author` (a name), `mine`, `takes`, `revision`, `size`, `made_with` (the module's version), `created_at`, `updated_at` and,
  when an admin hid it, `hidden`: then only its author and admins see it.
- Sharing and reporting can't be called by a module (`unknown_method`): the web app asks the person in a window of its own
  and sends it. `POST /api/ext/<id>/gallery` `{id?, key?, kind, title, title_localized?, description?, description_localized?,
  languages?, card?, content}` → `{"result": {"shared": {"id", "revision", "hidden"?}}}`; with the `id` of one's own it takes the place of
  what is there, and takes, reports and hiding stay. `key` is the module's own name for it: what this person shared under the same
  one is never there twice, also when the answer got lost the first time. `POST /api/ext/<id>/gallery/<item>/report` `{reason?}` →
  `{"result": {"reported": true}}`.
- Refused with 404 `gone`, 403 `not_yours`, 413 `too_big`, 409 `gallery_full` (50 items for each person and module, and
  `MODULE_GALLERY_MB`, 100, for a module in all) and 429 `rate_limited` (20 shares a day for each person and module).
- It stays while the module is off, and goes with the account of who shared it and with the module. Copies that others took are
  theirs.

**Note changes** (`app/note_events.py`): SQLAlchemy session events collect which notes a transaction created, changed or
deleted, whoever did it (app, AI apps, modules, live editing). Listeners registered with `before_commit` run inside that
transaction, ones with `after_commit` after it. Two use it:

- *Live events* (permission `events`): `app/live_wake.py` wakes the live server, whose socket `/api/events/ws`
  (`live_server/events.py`) tells the people who can see the note `{"type": "changed"}`. The web app then syncs and tells
  the open modules which notes changed. It says nothing about the notes themselves, and without the live server the app
  polls.
- *Webhooks* (permission `webhooks`, `webhooks.py`): `"webhook": {"url", "events", "include"}` in `module.json` sends note
  changes to the module's own server for the people who agreed. The consent names the host and whether the notes go along
  (`webhooks:<ids|note>:<host>`), so a version that changes either asks again. Changes wait in `module_deliveries`, one row
  per person and note, until `MODULE_WEBHOOK_DELAY` (10) seconds after the last edit, at most `MODULE_WEBHOOK_MAX_WAIT`
  (60) after the first. The `main` worker sends them from its own thread, signed as
  [Standard Webhooks](https://www.standardwebhooks.com) describes (HMAC-SHA256), and tries again after 30 s, 2 min,
  10 min, 1 h, 4 h and 4 h. `app/safe_http.py` makes the request: public addresses only, checked and pinned at the same
  lookup, no redirects, 10 seconds in all, and it is over with the status: the answer's body isn't read. Trouble with one
  message is logged and leaves the others alone, and a slow receiver gives up its turn after 10 seconds.
  `MODULE_WEBHOOK_ALLOW_PRIVATE` lifts that for local tests; never set it in
  production.

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/admin/modules/<id>/webhook` | | the webhook with `last_ok_at`, `last_error`, `last_error_at`, `waiting` and `secret` |
| POST | `/api/admin/modules/<id>/webhook/secret` | | the same with a new secret; the old one stops working at once |
| POST | `/api/admin/modules/<id>/webhook/test` | | sends `webhook.test` now: `{ok, error}` |
| GET | `/api/admin/module-gallery?q=&reported=1&hidden=0&page=&per_page=` | | `{items, total, page, per_page}` of all modules, newest first: items as above with `hidden`, `module: {id, name, name_localized?}`, `report_count` and up to 20 `reports: [{user_id, reason, created_at}]`; `hidden=1` or `0`: only hidden ones, or none of them |
| PATCH | `/api/admin/module-gallery/<item>` | `{hidden?, clear_reports?}` | the item |
| DELETE | `/api/admin/module-gallery/<item>` | | `{ok}` |
