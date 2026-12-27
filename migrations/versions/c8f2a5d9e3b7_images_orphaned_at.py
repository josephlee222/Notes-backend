"""images.orphaned_at: since when nothing has used an uploaded file (app/file_uses.py)

Empty for every file at first, so whatever an update finds unused still has all its days ahead of it.

Revision ID: c8f2a5d9e3b7
Revises: f3b8d1c6a2e7
Create Date: 2026-12-27 09:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'c8f2a5d9e3b7'
down_revision = 'f3b8d1c6a2e7'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('images', sa.Column('orphaned_at', sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column('images', 'orphaned_at')
