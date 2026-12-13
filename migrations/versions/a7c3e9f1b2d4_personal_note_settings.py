"""personal note settings: each collaborator's own pin, archive, colour, labels and reminder

Owners keep using the columns on notes; a collaborator's choices live on their note_collaborators row,
so organising a shared note no longer changes it for anyone else.

Revision ID: a7c3e9f1b2d4
Revises: f2b6d8e4a1c7
Create Date: 2026-12-13 08:10:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'a7c3e9f1b2d4'
down_revision = 'f2b6d8e4a1c7'
branch_labels = None
depends_on = None


def upgrade():
    # Plain ADD COLUMNs: SQLite adds them in place (a batch would copy the table).
    op.add_column('note_collaborators', sa.Column('pinned', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('note_collaborators', sa.Column('archived', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('note_collaborators', sa.Column('color', sa.String(length=32), nullable=True))
    op.add_column('note_collaborators', sa.Column('tags', sa.Text(), nullable=False, server_default='[]'))
    op.add_column('note_collaborators', sa.Column('reminder_at', sa.DateTime(), nullable=True))
    op.add_column('note_collaborators', sa.Column('reminder_sent_at', sa.DateTime(), nullable=True))
    op.add_column('note_collaborators', sa.Column('settings_at', sa.DateTime(), nullable=True))
    op.create_index('ix_note_collaborators_reminder_at', 'note_collaborators', ['reminder_at'])
    op.create_index('ix_note_collaborators_user_settings', 'note_collaborators', ['user_id', 'settings_at'])


def downgrade():
    op.drop_index('ix_note_collaborators_user_settings', 'note_collaborators')
    op.drop_index('ix_note_collaborators_reminder_at', 'note_collaborators')
    with op.batch_alter_table('note_collaborators') as b:
        for c in ('settings_at', 'reminder_sent_at', 'reminder_at', 'tags', 'color', 'archived', 'pinned'):
            b.drop_column(c)
