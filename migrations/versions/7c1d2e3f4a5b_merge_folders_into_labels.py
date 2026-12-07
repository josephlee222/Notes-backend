"""merge folders into labels

Every note with a folder gets the folder name added to its tags (case-insensitive dedupe), its
folder cleared, and its updated_at/synced_at bumped so clients pick it up on the next ?since sync.

Revision ID: 7c1d2e3f4a5b
Revises: 382be305ac15
Create Date: 2026-12-07 21:00:00

"""
import json
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa


revision = '7c1d2e3f4a5b'
down_revision = '382be305ac15'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = conn.execute(sa.text(
        "SELECT id, tags, folder FROM notes WHERE folder IS NOT NULL AND TRIM(folder) != ''")).fetchall()
    for note_id, tags_json, folder in rows:
        try:
            tags = json.loads(tags_json or "[]")
            if not isinstance(tags, list):
                tags = []
        except ValueError:
            tags = []
        folder = folder.strip()[:64]
        if folder.lower() not in {str(t).lower() for t in tags}:
            tags.append(folder)
        conn.execute(
            sa.text("UPDATE notes SET tags = :tags, folder = NULL, updated_at = :now, synced_at = :now WHERE id = :id"),
            {"tags": json.dumps(tags), "now": now, "id": note_id},
        )
    conn.execute(sa.text("UPDATE notes SET folder = NULL WHERE folder IS NOT NULL"))


def downgrade():
    # Folder names stay as labels; nothing to undo.
    pass
