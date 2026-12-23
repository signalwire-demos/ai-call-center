"""Add callbacks.scheduled_for: when the caller asked to be called.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0

NULL means as soon as someone is free, which is what every existing row
meant. ``due_announced_at`` is set when agents have been told a scheduled
callback is due, so they are told once.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd6e7f8a9b0c1'
down_revision = 'c5d6e7f8a9b0'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('callbacks', sa.Column('scheduled_for', sa.DateTime(), nullable=True))
    op.add_column('callbacks', sa.Column('due_announced_at', sa.DateTime(), nullable=True))
    op.create_index('ix_callbacks_scheduled_for', 'callbacks', ['scheduled_for'])


def downgrade():
    op.drop_index('ix_callbacks_scheduled_for', table_name='callbacks')
    op.drop_column('callbacks', 'due_announced_at')
    op.drop_column('callbacks', 'scheduled_for')
