"""AI apps module: start of its own migration branch

Empty on purpose. The module's tables (oauth_clients, oauth_codes, mcp_grants, mcp_tokens and mcp_audit) were created on the core branch before modules had
branches, so this revision adopts them as they are. The module's later schema changes go on this branch:
    flask db revision -m "..." --head ai@head

Revision ID: e4a3d38ac048
Depends on: c5e1a7d3f9b0 (core, where the tables now stand)
"""

revision = "e4a3d38ac048"
down_revision = None
branch_labels = ("ai",)
depends_on = "c5e1a7d3f9b0"


def upgrade():
    pass


def downgrade():
    pass
