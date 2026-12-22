"""Workspace bootstrap for the public build.

Every deployment has exactly one workspace unless a hosted extension
(``callcenter_demo``, private) provisions more. The template/default
workspace row (id 1) is what migrations create and what every row in a
clone-and-own install belongs to; this module only guarantees it exists on
schema paths that bypass migrations (``db.create_all()`` in dev/tests).
"""
from __future__ import annotations

import logging
import uuid

from app import db
from app.models import Workspace
from app.tenancy import DEFAULT_WORKSPACE_ID

logger = logging.getLogger(__name__)


def ensure_default_workspace() -> None:
    """Guarantee the default/template workspace row exists (id 1).

    Migration u1v2w3x4y5z6 creates it on every migrated DB; this covers
    dev paths that build the schema via db.create_all() instead.
    """
    try:
        if db.session.get(Workspace, DEFAULT_WORKSPACE_ID) is not None:
            return
        db.session.execute(
            db.text(
                "INSERT INTO workspaces (id, public_id, name, status, created_at, last_active_at) "
                "VALUES (:id, :pid, 'My Call Center', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {'id': DEFAULT_WORKSPACE_ID, 'pid': str(uuid.uuid4())},
        )
        db.session.execute(
            db.text("SELECT setval('workspaces_id_seq', (SELECT MAX(id) FROM workspaces))")
        )
        db.session.commit()
        logger.warning("ensure_default_workspace: created missing default workspace row")
    except Exception as exc:
        db.session.rollback()
        logger.error("ensure_default_workspace failed: %s", exc)
