"""Add transcriptions.utterance_id, unique.

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4

SignalWire gives every utterance an id. Rows didn't keep it, so an
utterance event delivered twice (a retry) was stored and shown twice. Older
rows stay NULL, which the unique index allows any number of.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd0e1f2a3b4c5'
down_revision = 'c9d0e1f2a3b4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('transcriptions') as batch:
        batch.add_column(sa.Column('utterance_id', sa.String(64), nullable=True))
    op.create_index('uq_transcriptions_utterance_id', 'transcriptions', ['utterance_id'], unique=True)


def downgrade():
    op.drop_index('uq_transcriptions_utterance_id', table_name='transcriptions')
    with op.batch_alter_table('transcriptions') as batch:
        batch.drop_column('utterance_id')
