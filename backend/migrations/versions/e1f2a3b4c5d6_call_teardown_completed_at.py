"""Add calls.teardown_completed_at.

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5

The watchdog, the hold release, the return check, the AI's hangup report and
the call-status webhook could each tear down the same call, and each
announced it, so an agent's screen was reset after they had moved on. The
teardown now claims this column first. Unindexed: it is only ever read by
the claim's own row.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e1f2a3b4c5d6'
down_revision = 'd0e1f2a3b4c5'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('calls') as batch:
        batch.add_column(sa.Column('teardown_completed_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('calls') as batch:
        batch.drop_column('teardown_completed_at')
