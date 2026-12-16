"""Public notebooks module: start of its own migration branch

Empty on purpose. The module's tables (notebooks) were created on the core branch before modules had
branches, so this revision adopts them as they are. The module's later schema changes go on this branch:
    flask db revision -m "..." --head notebooks@head

Revision ID: 865a955dd473
Depends on: c5e1a7d3f9b0 (core, where the tables now stand)
"""

revision = "865a955dd473"
down_revision = None
branch_labels = ("notebooks",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    pass


def downgrade():
    pass
