"""Marketplace module: start of its own migration branch

Empty on purpose. The module's tables (template_listings and template_reports) were created on the core branch before modules had
branches, so this revision adopts them as they are. The module's later schema changes go on this branch:
    flask db revision -m "..." --head marketplace@head

Revision ID: 64a7fdee601a
Depends on: c5e1a7d3f9b0 (core, where the tables now stand)
"""

revision = "64a7fdee601a"
down_revision = None
branch_labels = ("marketplace",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    pass


def downgrade():
    pass
