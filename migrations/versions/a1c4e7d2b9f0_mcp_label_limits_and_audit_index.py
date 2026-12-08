"""MCP: per-connection label limits, audit (grant, time) index and call duration

Revision ID: a1c4e7d2b9f0
Revises: 365478ef10e2
Create Date: 2026-12-08 10:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'a1c4e7d2b9f0'
down_revision = '365478ef10e2'
branch_labels = None
depends_on = None


def upgrade():
    # Plain ADD COLUMN / CREATE INDEX: no table rebuild needed on SQLite.
    op.add_column('mcp_grants', sa.Column('label_limit_json', sa.Text(), nullable=True))
    op.add_column('mcp_audit', sa.Column('duration_ms', sa.Integer(), nullable=True))
    op.create_index('ix_mcp_audit_grant_created', 'mcp_audit', ['grant_id', 'created_at'], unique=False)


def downgrade():
    op.drop_index('ix_mcp_audit_grant_created', table_name='mcp_audit')
    with op.batch_alter_table('mcp_audit', schema=None) as batch_op:
        batch_op.drop_column('duration_ms')
    with op.batch_alter_table('mcp_grants', schema=None) as batch_op:
        batch_op.drop_column('label_limit_json')
