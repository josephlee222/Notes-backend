"""Custom modules: module_data (what they keep per person), module_hooks and module_deliveries (webhooks)

Revision ID: a8f1c3e5b7d9
Revises: d4e2a9b7c1f3
"""
import sqlalchemy as sa
from alembic import op

revision = "a8f1c3e5b7d9"
down_revision = "d4e2a9b7c1f3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "module_data",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("module_id", sa.String(40), primary_key=True),
        sa.Column("key", sa.String(128), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_module_data_module_id", "module_data", ["module_id"])
    op.create_table(
        "module_hooks",
        sa.Column("module_id", sa.String(40), primary_key=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("secret", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_ok_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(200), nullable=True),
        sa.Column("last_error_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "module_deliveries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("module_id", sa.String(40), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("note_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("uid", sa.String(32), nullable=False),
        sa.Column("rev", sa.Integer(), nullable=False),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("latest_at", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.UniqueConstraint("module_id", "user_id", "note_id", name="uq_module_delivery"),
    )
    op.create_index("ix_module_deliveries_user_id", "module_deliveries", ["user_id"])
    op.create_index("ix_module_deliveries_due_at", "module_deliveries", ["due_at"])


def downgrade():
    op.drop_index("ix_module_deliveries_due_at", table_name="module_deliveries")
    op.drop_index("ix_module_deliveries_user_id", table_name="module_deliveries")
    op.drop_table("module_deliveries")
    op.drop_table("module_hooks")
    op.drop_index("ix_module_data_module_id", table_name="module_data")
    op.drop_table("module_data")
