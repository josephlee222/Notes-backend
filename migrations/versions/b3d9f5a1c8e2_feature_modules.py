"""feature modules: the admin's policy per module and each user's own choice

Revision ID: b3d9f5a1c8e2
Revises: a7c3e9f1b2d4
Create Date: 2026-12-15 17:30:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'b3d9f5a1c8e2'
down_revision = 'a7c3e9f1b2d4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'module_policies',
        sa.Column('module_id', sa.String(length=40), primary_key=True),
        sa.Column('policy', sa.String(length=16), nullable=False),
        sa.Column('config', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
    )
    op.create_table(
        'user_modules',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), primary_key=True),
        sa.Column('module_id', sa.String(length=40), primary_key=True),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table('user_modules')
    op.drop_table('module_policies')
