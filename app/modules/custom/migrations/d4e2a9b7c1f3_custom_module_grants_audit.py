"""Custom modules: module_grants (what each person let a module do) and module_audit (its calls)

Revision ID: d4e2a9b7c1f3
Revises: f3b8c1d6a2e9
"""
import sqlalchemy as sa
from alembic import op

revision = "d4e2a9b7c1f3"
down_revision = "f3b8c1d6a2e9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "module_grants",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("module_id", sa.String(40), primary_key=True),
        sa.Column("permissions", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("granted_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "module_audit",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("module_id", sa.String(40), nullable=False),
        sa.Column("version", sa.String(40), nullable=True),
        sa.Column("method", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("note_id", sa.String(36), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_module_audit_user_id", "module_audit", ["user_id"])
    op.create_index("ix_module_audit_created_at", "module_audit", ["created_at"])
    op.create_index("ix_module_audit_module_created", "module_audit", ["module_id", "created_at"])


def downgrade():
    op.drop_index("ix_module_audit_module_created", table_name="module_audit")
    op.drop_index("ix_module_audit_created_at", table_name="module_audit")
    op.drop_index("ix_module_audit_user_id", table_name="module_audit")
    op.drop_table("module_audit")
    op.drop_table("module_grants")
