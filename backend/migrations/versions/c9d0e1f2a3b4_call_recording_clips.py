"""Add calls.recording_clips.

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3

The clips an agent makes with the Record button. Only the first was kept,
in calls.recording_url and only when the call had no recording yet, so
with the whole-call recording on, every clip was lost.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c9d0e1f2a3b4'
down_revision = 'b8c9d0e1f2a3'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('calls') as batch:
        batch.add_column(sa.Column('recording_clips', sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table('calls') as batch:
        batch.drop_column('recording_clips')
