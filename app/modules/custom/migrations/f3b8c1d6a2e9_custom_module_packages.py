"""Custom modules: start of their branch, with module_packages (one row per installed version)

Revision ID: f3b8c1d6a2e9
Depends on: c5e1a7d3f9b0 (core: module_policies and user_modules, which custom modules share)
"""
import sqlalchemy as sa
from alembic import op

revision = "f3b8c1d6a2e9"
down_revision = None
branch_labels = ("custom",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    op.create_table(
        "module_packages",
        sa.Column("module_id", sa.String(40), primary_key=True),
        sa.Column("version", sa.String(40), primary_key=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("host_api", sa.Integer(), nullable=False),
        sa.Column("manifest", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("files", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("installed_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("installed_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_module_packages_active", "module_packages", ["active"])


def downgrade():
    op.drop_index("ix_module_packages_active", table_name="module_packages")
    op.drop_table("module_packages")
