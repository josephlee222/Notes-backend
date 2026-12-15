"""AI apps switches become the AI apps module: the server switch is its policy, "Allow AI apps" each user's choice

Copies today's values, so nobody's AI access changes: app_settings mcp_enabled=false -> module_policies ai=off,
users.mcp_enabled -> user_modules (ai). Then drops the old column and setting. Downgrade copies them back.

Revision ID: c5e1a7d3f9b0
Revises: b3d9f5a1c8e2
Create Date: 2026-12-15 19:10:00

"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa


revision = 'c5e1a7d3f9b0'
down_revision = 'b3d9f5a1c8e2'
branch_labels = None
depends_on = None


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def upgrade():
    conn = op.get_bind()
    now = _now()
    off = conn.execute(sa.text("SELECT value FROM app_settings WHERE key = 'mcp_enabled'")).scalar() == 'false'
    if off and conn.execute(sa.text("SELECT 1 FROM module_policies WHERE module_id = 'ai'")).first() is None:
        conn.execute(sa.text("INSERT INTO module_policies (module_id, policy, updated_at) VALUES ('ai', 'off', :t)"),
                     {"t": now})
    conn.execute(sa.text("DELETE FROM app_settings WHERE key = 'mcp_enabled'"))
    conn.execute(sa.text(
        "INSERT INTO user_modules (user_id, module_id, enabled, updated_at) "
        "SELECT id, 'ai', :on, :t FROM users WHERE mcp_enabled = :on "
        "AND id NOT IN (SELECT user_id FROM user_modules WHERE module_id = 'ai')"), {"on": True, "t": now})
    with op.batch_alter_table('users') as batch:
        batch.drop_column('mcp_enabled')


def downgrade():
    with op.batch_alter_table('users') as batch:
        batch.add_column(sa.Column('mcp_enabled', sa.Boolean(), nullable=False, server_default=sa.false()))
    conn = op.get_bind()
    conn.execute(sa.text(
        "UPDATE users SET mcp_enabled = :on WHERE id IN "
        "(SELECT user_id FROM user_modules WHERE module_id = 'ai' AND enabled = :on)"), {"on": True})
    conn.execute(sa.text("DELETE FROM user_modules WHERE module_id = 'ai'"))
    if conn.execute(sa.text("SELECT policy FROM module_policies WHERE module_id = 'ai'")).scalar() == 'off':
        conn.execute(sa.text("INSERT INTO app_settings (key, value, updated_at) VALUES ('mcp_enabled', 'false', :t)"),
                     {"t": _now()})
    conn.execute(sa.text("DELETE FROM module_policies WHERE module_id = 'ai'"))
