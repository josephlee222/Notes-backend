"""live editing: shared Yjs documents, their update log and open editors

Revision ID: d5e1f7a9c2b4
Revises: c4d8a2e6f1b3
Create Date: 2026-12-09 11:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'd5e1f7a9c2b4'
down_revision = 'c4d8a2e6f1b3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'note_live_docs',
        sa.Column('note_id', sa.String(length=36), sa.ForeignKey('notes.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('state', sa.LargeBinary(), nullable=False),
        sa.Column('state_seq', sa.Integer(), nullable=False),
        sa.Column('synced_hash', sa.String(length=64), nullable=False),
        sa.Column('synced_title', sa.Text(), nullable=True),
        sa.Column('synced_content', sa.Text(), nullable=True),
        sa.Column('session', sa.String(length=32), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
    )
    op.create_table(
        'note_live_updates',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('note_id', sa.String(length=36), sa.ForeignKey('notes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('client_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index('ix_note_live_updates_note_id_id', 'note_live_updates', ['note_id', 'id'])
    op.create_table(
        'note_live_clients',
        sa.Column('note_id', sa.String(length=36), sa.ForeignKey('notes.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('client_id', sa.String(length=64), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('cursor', sa.Text(), nullable=True),
        sa.Column('seen_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_note_live_clients_user_id', 'note_live_clients', ['user_id'])
    op.create_index('ix_note_live_clients_seen_at', 'note_live_clients', ['seen_at'])


def downgrade():
    op.drop_table('note_live_clients')
    op.drop_index('ix_note_live_updates_note_id_id', table_name='note_live_updates')
    op.drop_table('note_live_updates')
    op.drop_table('note_live_docs')
