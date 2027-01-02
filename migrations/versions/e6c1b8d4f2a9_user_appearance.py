"""users.appearance: what the web app looks like, for all devices of an account (app/appearance.py)

Empty for everyone there is: the app looks as it always did.

Revision ID: e6c1b8d4f2a9
Revises: d7b3e9a1f5c2
Create Date: 2027-01-02 08:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'e6c1b8d4f2a9'
down_revision = 'd7b3e9a1f5c2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('appearance', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('users', 'appearance')
