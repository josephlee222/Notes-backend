"""Comments module: start of its own migration branch

Empty on purpose. The module's tables (note_comments) were created on the core branch before modules had
branches, so this revision adopts them as they are. The module's later schema changes go on this branch:
    flask db revision -m "..." --head comments@head

Revision ID: 40f7acddf916
Depends on: c5e1a7d3f9b0 (core, where the tables now stand)
"""

revision = "40f7acddf916"
down_revision = None
branch_labels = ("comments",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    pass


def downgrade():
    pass
