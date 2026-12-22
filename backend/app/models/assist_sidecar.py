"""AssistSidecar: a version of Agent Assist an admin has set up.

Assist is SignalWire's ``ai_sidecar`` attached to a live call. A sidecar row
is what an admin decides about it for some calls: what it should pay
attention to (its scope, in their words), and which of the tools bound to
Assist it may use and how. Queues pick a sidecar; one can be the workspace's
default for calls whose queue picked none. A call with no sidecar gets
Assist as it comes: no scope of its own, every bound tool, lookups run at
once and anything else waits for the agent.

See ``app/services/assist_sidecars.py`` for how a call finds its sidecar.
"""
from datetime import datetime

from app import db
from app.tenancy import WorkspaceScoped


class AssistSidecar(WorkspaceScoped, db.Model):
    __tablename__ = 'assist_sidecars'

    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(
        # Deleted with its workspace (the migration sets ON DELETE CASCADE).
        db.Integer, db.ForeignKey('workspaces.id', ondelete='CASCADE'), nullable=False, index=True,
    )
    name = db.Column(db.String(80), nullable=False)
    # What this sidecar is for, as the admin wrote it. Goes into the prompt.
    scope = db.Column(db.Text, nullable=True)
    # {tool name: 'off' | 'auto' | 'confirm'}. A tool not named here follows
    # the default (assist_tools.needs_confirm).
    tools = db.Column(db.JSON, nullable=False, default=dict)
    # Slugs of the queues whose calls use this sidecar.
    queue_slugs = db.Column(db.JSON, nullable=False, default=list)
    # Used by calls whose queue picked no sidecar (and calls with no queue).
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False,
    )

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'scope': self.scope or '',
            'tools': dict(self.tools or {}),
            'queue_slugs': list(self.queue_slugs or []),
            'is_default': bool(self.is_default),
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
