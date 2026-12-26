"""Locked notes: encrypted versions and removed locks; every note: its last saves

note_versions.encrypted, users.old_locks, and notes.saves (so a save that is sent twice counts once).

Also says in the log how many locked notes hold readable text next to their encrypted one, which earlier versions of
the app could leave behind. It changes none of them.

Revision ID: e4a7c2f9d1b6
Revises: c5e1a7d3f9b0
Create Date: 2026-12-26 18:20:00

"""
import logging

from alembic import op
import sqlalchemy as sa


revision = 'e4a7c2f9d1b6'
down_revision = 'c5e1a7d3f9b0'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('note_versions', sa.Column('encrypted', sa.Text(), nullable=True))
    op.add_column('users', sa.Column('old_locks', sa.Text(), nullable=True))
    op.add_column('notes', sa.Column('saves', sa.Text(), nullable=True))
    count = lambda more: op.get_bind().execute(sa.text(  # noqa: E731
        f"SELECT count(*) FROM notes WHERE encrypted IS NOT NULL AND NOT purged{more}")).scalar()
    logging.getLogger('alembic.runtime.migration').info(
        "Locked notes: %s, of which with readable text next to the encrypted one: %s", count(""),
        count(" AND (title <> '' OR content <> '')"))


def downgrade():
    op.execute("DELETE FROM note_versions WHERE encrypted IS NOT NULL")
    op.drop_column('notes', 'saves')
    with op.batch_alter_table('users') as batch:
        batch.drop_column('old_locks')
    with op.batch_alter_table('note_versions') as batch:
        batch.drop_column('encrypted')
