"""image sizes: images.width/height and notes.image_sizes, so apps reserve space before pictures load

Older images are measured afterwards by the slow worker (thumbs.backfill_sizes), which also fills in the
notes that embed them.

Revision ID: f2b6d8e4a1c7
Revises: e8a3c5b7d9f1
Create Date: 2026-12-11 05:20:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'f2b6d8e4a1c7'
down_revision = 'e8a3c5b7d9f1'
branch_labels = None
depends_on = None


def upgrade():
    # Plain ADD COLUMNs: SQLite adds them in place (a batch would copy whole tables).
    op.add_column('images', sa.Column('width', sa.Integer(), nullable=True))
    op.add_column('images', sa.Column('height', sa.Integer(), nullable=True))
    op.add_column('notes', sa.Column('image_sizes', sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table('notes') as b:
        b.drop_column('image_sizes')
    with op.batch_alter_table('images') as b:
        b.drop_column('height')
        b.drop_column('width')
