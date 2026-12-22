"""Sidecars: versions of Agent Assist an admin sets up.

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8

A sidecar has a name, a scope the admin writes, and a choice per tool (off,
runs at once, or waits for the agent). Queues pick one, and one can be the
workspace's default. With no rows a call gets Assist as before.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b4c5d6e7f8a9'
down_revision = 'a3b4c5d6e7f8'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'assist_sidecars',
        sa.Column('id', sa.Integer(), primary_key=True),
        # A workspace takes its sidecars with it: whatever deletes one (a
        # hosted build clears visitors' workspaces) need not know this table.
        sa.Column('workspace_id', sa.Integer(),
                  sa.ForeignKey('workspaces.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('scope', sa.Text(), nullable=True),
        sa.Column('tools', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('queue_slugs', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('is_default', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_assist_sidecars_workspace_id', 'assist_sidecars', ['workspace_id'])


def downgrade():
    op.drop_index('ix_assist_sidecars_workspace_id', table_name='assist_sidecars')
    op.drop_table('assist_sidecars')
