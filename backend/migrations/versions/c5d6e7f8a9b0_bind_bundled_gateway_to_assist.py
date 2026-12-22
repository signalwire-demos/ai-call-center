"""The bundled DemoShop gateway is bound to Agent Assist too.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9

Assist can use the tools on gateways bound to ``assist``. The bundled
DemoShop gateway was seeded for the sales and support AI specialists only,
so a new install showed Assist with no tools and its widget never opened.
Every row for that gateway gains the binding; untick "Agent Assist" on the
gateway in Settings > External Tools to take it away. Gateways an admin
added are not touched.
"""
import json

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c5d6e7f8a9b0'
down_revision = 'b4c5d6e7f8a9'
branch_labels = None
depends_on = None

BUNDLED_GATEWAY_URL = 'http://demo-mcp-gateway:8100'


def _rows(bind):
    return bind.execute(sa.text(
        "SELECT id, bound_agent_ids FROM mcp_gateway_configs "
        "WHERE rtrim(gateway_url, '/') = :url"), {'url': BUNDLED_GATEWAY_URL}).fetchall()


def _bound(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = []
    return list(value) if isinstance(value, list) else []


def _write(bind, row_id, bound):
    bind.execute(sa.text("UPDATE mcp_gateway_configs SET bound_agent_ids = :bound WHERE id = :id")
                 .bindparams(sa.bindparam('bound', type_=sa.JSON)), {'bound': bound, 'id': row_id})


def upgrade():
    bind = op.get_bind()
    for row_id, value in _rows(bind):
        bound = _bound(value)
        if 'assist' not in bound:
            _write(bind, row_id, bound + ['assist'])


def downgrade():
    bind = op.get_bind()
    for row_id, value in _rows(bind):
        bound = _bound(value)
        if 'assist' in bound:
            _write(bind, row_id, [b for b in bound if b != 'assist'])
