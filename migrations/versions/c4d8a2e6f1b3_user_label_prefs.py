"""users.label_prefs: pinned labels, label colours and sort order

Revision ID: c4d8a2e6f1b3
Revises: b7e2d4f1c3a8
Create Date: 2026-12-09 05:10:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'c4d8a2e6f1b3'
down_revision = 'b7e2d4f1c3a8'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('label_prefs', sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('label_prefs')
