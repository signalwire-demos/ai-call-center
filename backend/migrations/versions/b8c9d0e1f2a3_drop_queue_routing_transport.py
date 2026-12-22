"""Drop queues.routing_transport.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2

The per-queue choice between the conference transport and an experimental
two-leg bridge. The bridge parked callers in SignalWire's native queue and
never took them out of ours, misread that queue's events (a caller who hung
up while waiting was never closed), skipped the hold cap and could not honour
the language policy. Conference is the one transport now, so there is
nothing left to choose. calls.transport stays: it records what a call used.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b8c9d0e1f2a3'
down_revision = 'a7b8c9d0e1f2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('queues') as batch:
        batch.drop_column('routing_transport')


def downgrade():
    with op.batch_alter_table('queues') as batch:
        batch.add_column(sa.Column(
            'routing_transport', sa.String(20),
            nullable=False, server_default='conference',
        ))
