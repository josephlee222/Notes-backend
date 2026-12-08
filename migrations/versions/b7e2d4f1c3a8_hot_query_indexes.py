"""Combined indexes for sync, note lists and version history

Revision ID: b7e2d4f1c3a8
Revises: a1c4e7d2b9f0
Create Date: 2026-12-08 13:20:00

"""
from alembic import op


revision = 'b7e2d4f1c3a8'
down_revision = 'a1c4e7d2b9f0'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index('ix_notes_user_synced', 'notes', ['user_id', 'synced_at'], unique=False)
    op.create_index('ix_notes_user_updated', 'notes', ['user_id', 'updated_at'], unique=False)
    op.create_index('ix_note_versions_note_created', 'note_versions', ['note_id', 'created_at'], unique=False)


def downgrade():
    op.drop_index('ix_note_versions_note_created', table_name='note_versions')
    op.drop_index('ix_notes_user_updated', table_name='notes')
    op.drop_index('ix_notes_user_synced', table_name='notes')
