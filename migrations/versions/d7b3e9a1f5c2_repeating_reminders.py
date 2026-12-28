"""reminder_repeat on notes and note_collaborators: the rule a repeating reminder goes by (app/repeat.py)

Empty for every reminder there is: those ring once, as before.

Revision ID: d7b3e9a1f5c2
Revises: c8f2a5d9e3b7
Create Date: 2026-12-28 09:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'd7b3e9a1f5c2'
down_revision = 'c8f2a5d9e3b7'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('notes', 'note_collaborators'):
        op.add_column(table, sa.Column('reminder_repeat', sa.String(160), nullable=True))


def downgrade():
    for table in ('notes', 'note_collaborators'):
        op.drop_column(table, 'reminder_repeat')
