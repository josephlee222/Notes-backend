"""When a note was last written in, labels stored as they are written, and what deleting left behind

- notes.edited_at (when the title or text last changed, what lists show) and notes.settings_at (when a pin, label,
  colour or reminder last changed), so that organising a note no longer makes it look edited.
- Labels are stored as they are written (\u4ed5\u4e8b, not its \\u codes), so they can be found and compared.
- Notes that were deleted forever lose what was still kept of them: the encrypted text of locked ones, text read from
  their pictures, comments.
- Templates on the marketplace lose their labels: they were copied from the author's note without saying so.
- The AI activity log loses the summaries that could hold a title or a task: it promises ids and counts only.
- notebooks.label has room for a nested label.

Revision ID: f3b8d1c6a2e7
Revises: e4a7c2f9d1b6
Create Date: 2026-12-26 21:30:00

"""
import json
import re

from alembic import op
import sqlalchemy as sa


revision = 'f3b8d1c6a2e7'
down_revision = 'e4a7c2f9d1b6'
branch_labels = None
depends_on = None

HALF_CHARACTER = re.compile("[\ud800-\udfff]")


def _rewrite_labels(conn, readable):
    """Write every stored list of labels again: readable, or with \\u codes as before."""
    for table in ('notes', 'note_collaborators', 'template_listings'):
        rows = conn.execute(sa.text(f"SELECT id, tags FROM {table} WHERE tags <> '[]'")).all()
        for row in rows:
            try:
                tags = json.loads(row.tags)
            except (TypeError, ValueError):
                continue
            if not isinstance(tags, list):
                continue
            if readable:
                tags = [HALF_CHARACTER.sub("\ufffd", t) if isinstance(t, str) else t for t in tags]
            text = json.dumps(tags, ensure_ascii=not readable)
            if text != row.tags:
                conn.execute(sa.text(f"UPDATE {table} SET tags = :tags WHERE id = :id"), {"tags": text, "id": row.id})


def upgrade():
    conn = op.get_bind()
    op.add_column('notes', sa.Column('edited_at', sa.DateTime(), nullable=True))
    op.add_column('notes', sa.Column('settings_at', sa.DateTime(), nullable=True))
    op.execute("UPDATE notes SET edited_at = updated_at")
    op.drop_index('ix_notes_user_updated', table_name='notes')
    op.create_index('ix_notes_user_edited', 'notes', ['user_id', 'edited_at'])
    op.execute("UPDATE template_listings SET tags = '[]' WHERE tags <> '[]'")
    _rewrite_labels(conn, readable=True)
    op.execute("UPDATE notes SET encrypted = NULL, ocr_text = NULL, image_sizes = NULL, created_by_app = NULL, "
               "reminder_sent_at = NULL WHERE purged AND (encrypted IS NOT NULL OR ocr_text IS NOT NULL "
               "OR image_sizes IS NOT NULL OR created_by_app IS NOT NULL OR reminder_sent_at IS NOT NULL)")
    for table in ('note_versions', 'note_live_docs', 'note_live_updates', 'note_live_clients', 'note_comments',
                  'note_presence'):
        op.execute(f"DELETE FROM {table} WHERE note_id IN (SELECT id FROM notes WHERE purged)")
    op.execute("UPDATE mcp_audit SET summary = NULL WHERE summary IS NOT NULL AND outcome NOT IN ('denied', 'limited')")
    with op.batch_alter_table('notebooks') as batch:
        batch.alter_column('label', existing_type=sa.String(length=64), type_=sa.String(length=255),
                           existing_nullable=False)


def downgrade():
    conn = op.get_bind()
    with op.batch_alter_table('notebooks') as batch:
        batch.alter_column('label', existing_type=sa.String(length=255), type_=sa.String(length=64),
                           existing_nullable=False)
    _rewrite_labels(conn, readable=False)
    op.drop_index('ix_notes_user_edited', table_name='notes')
    op.create_index('ix_notes_user_updated', 'notes', ['user_id', 'updated_at'])
    op.drop_column('notes', 'settings_at')
    op.drop_column('notes', 'edited_at')
