"""Add queues.sla_abandon_after_seconds and queues.requeue_keeps_place.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6

Two service-level choices that were fixed in code, now per queue:
- a caller who hangs up after waiting this many seconds counts as a missed
  service level (NULL: hang-ups don't count). They never counted, so a queue
  whose callers gave up after five minutes could show 100%.
- a caller put back in the queue (a declined offer, Return to queue) keeps
  their place by the time they've already waited, instead of going to the
  back of their priority.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f2a3b4c5d6e7'
down_revision = 'e1f2a3b4c5d6'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('queues') as batch:
        batch.add_column(sa.Column('sla_abandon_after_seconds', sa.Integer(), nullable=True,
                                   server_default='10'))
        batch.add_column(sa.Column('requeue_keeps_place', sa.Boolean(), nullable=False,
                                   server_default=sa.true()))


def downgrade():
    with op.batch_alter_table('queues') as batch:
        batch.drop_column('requeue_keeps_place')
        batch.drop_column('sla_abandon_after_seconds')
