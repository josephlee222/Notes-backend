"""Custom modules: module_gallery (what people share in them) and module_gallery_reports

Revision ID: b9d2f4a6c8e1
Revises: c6d2e8a4f1b5
"""
import sqlalchemy as sa
from alembic import op

revision = "b9d2f4a6c8e1"
down_revision = "c6d2e8a4f1b5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "module_gallery",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("module_id", sa.String(40), nullable=False),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("said", sa.Text(), nullable=False),
        sa.Column("languages", sa.Text(), nullable=False),
        sa.Column("search", sa.Text(), nullable=False),
        sa.Column("card", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("made_with", sa.String(40), nullable=False),
        sa.Column("takes", sa.Integer(), nullable=False),
        sa.Column("hidden", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),  # last: see app/models.py
    )
    op.create_index("ix_module_gallery_author_id", "module_gallery", ["author_id"])
    op.create_index("ix_module_gallery_popular", "module_gallery", ["module_id", "hidden", "takes"])
    op.create_index("ix_module_gallery_new", "module_gallery", ["module_id", "hidden", "updated_at"])
    op.create_table(
        "module_gallery_reports",
        sa.Column("item_id", sa.String(36), sa.ForeignKey("module_gallery.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("module_gallery_reports")
    op.drop_index("ix_module_gallery_new", table_name="module_gallery")
    op.drop_index("ix_module_gallery_popular", table_name="module_gallery")
    op.drop_index("ix_module_gallery_author_id", table_name="module_gallery")
    op.drop_table("module_gallery")
