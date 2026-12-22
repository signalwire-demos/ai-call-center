"""Queues connect a caller through translation at once by default.

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7

The default was wait_then_translate at 60 seconds: hold a caller for an agent
who speaks their language, then settle for translation. On a floor with no
such agent that is a minute on hold for nobody, and it is what every queue
got. A caller is now connected at once and translated; holding out for a
speaker stays available as a choice (Settings, Call Handling).

Rows still carrying the old default exactly (wait_then_translate, 60) move to
the new one. A queue whose wait was changed keeps its setting.
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'a3b4c5d6e7f8'
down_revision = 'f2a3b4c5d6e7'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('queues') as batch:
        batch.alter_column('language_fallback_policy', server_default='translate_now')
    op.execute(
        "UPDATE queues SET language_fallback_policy = 'translate_now' "
        "WHERE language_fallback_policy = 'wait_then_translate' "
        "AND language_wait_seconds = 60"
    )


def downgrade():
    with op.batch_alter_table('queues') as batch:
        batch.alter_column('language_fallback_policy', server_default='wait_then_translate')
