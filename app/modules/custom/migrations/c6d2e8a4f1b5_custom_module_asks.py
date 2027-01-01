"""Custom modules: module_asks (what people asked an admin to install)

Revision ID: c6d2e8a4f1b5
Revises: a8f1c3e5b7d9
"""
import sqlalchemy as sa
from alembic import op

revision = "c6d2e8a4f1b5"
down_revision = "a8f1c3e5b7d9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "module_asks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("via", sa.String(40), nullable=False),
        sa.Column("module_id", sa.String(40), nullable=False),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("names", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("words", sa.String(300), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("answer", sa.String(300), nullable=False),
        sa.Column("asked_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("seen_at", sa.DateTime(), nullable=True),
        sa.Column("about", sa.Text(), nullable=False),
        sa.UniqueConstraint("user_id", "module_id", name="uq_module_ask"),
    )
    op.create_index("ix_module_asks_state", "module_asks", ["state"])


def downgrade():
    op.drop_index("ix_module_asks_state", table_name="module_asks")
    op.drop_table("module_asks")
