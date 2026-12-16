"""Live editing module: start of its own migration branch

Empty on purpose. The module's tables (note_live_docs, note_live_updates and note_live_clients) were created on the core branch before modules had
branches, so this revision adopts them as they are. The module's later schema changes go on this branch:
    flask db revision -m "..." --head live@head

Revision ID: dea3d8c3bbea
Depends on: c5e1a7d3f9b0 (core, where the tables now stand)
"""

revision = "dea3d8c3bbea"
down_revision = None
branch_labels = ("live",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    pass


def downgrade():
    pass
