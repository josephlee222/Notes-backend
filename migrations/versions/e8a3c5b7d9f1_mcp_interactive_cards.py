"""interactive cards for AI apps: user and per-app switches, client capability, audit view

Revision ID: e8a3c5b7d9f1
Revises: d5e1f7a9c2b4
Create Date: 2026-12-11 05:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'e8a3c5b7d9f1'
down_revision = 'd5e1f7a9c2b4'
branch_labels = None
depends_on = None


def upgrade():
    # Plain ADD COLUMNs: SQLite adds them in place (a batch would copy whole tables).
    op.add_column('users', sa.Column('mcp_views_enabled', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column('mcp_grants', sa.Column('views_enabled', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column('mcp_grants', sa.Column('ui_capable', sa.Boolean(), nullable=True))
    op.add_column('mcp_grants', sa.Column('client_name', sa.String(length=120), nullable=True))
    op.add_column('mcp_grants', sa.Column('client_version', sa.String(length=60), nullable=True))
    op.add_column('mcp_audit', sa.Column('view', sa.String(length=16), nullable=True))


def downgrade():
    with op.batch_alter_table('mcp_audit') as b:
        b.drop_column('view')
    with op.batch_alter_table('mcp_grants') as b:
        b.drop_column('client_version')
        b.drop_column('client_name')
        b.drop_column('ui_capable')
        b.drop_column('views_enabled')
    with op.batch_alter_table('users') as b:
        b.drop_column('mcp_views_enabled')
