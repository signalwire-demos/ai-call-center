from datetime import datetime
from app import db
from app.tenancy import WorkspaceScoped


class Conference(WorkspaceScoped, db.Model):
    """Model to track active conferences for agents and AI handlers."""

    __tablename__ = 'conferences'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    # Tenancy: nullable, derived from the owner user at flush when
    # resolvable; conference names stay globally unique.
    workspace_id = db.Column(
        db.Integer, db.ForeignKey('workspaces.id'), nullable=True, index=True,
    )
    conference_name = db.Column(db.String(255), unique=True, nullable=False, index=True)
    conference_type = db.Column(db.String(50), nullable=False)  # 'agent', 'ai', 'hold'

    # Owner info (mutually exclusive based on type)
    owner_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)  # For agent conferences
    owner_ai_agent = db.Column(db.String(100), nullable=True)  # For AI conferences (e.g., 'receptionist')
    queue_id = db.Column(db.String(50), nullable=True)  # For hold conferences
    call_id = db.Column(db.String(255), nullable=True, index=True)  # For interaction conferences: the call that created it

    # Status
    status = db.Column(db.String(50), default='active')  # 'active', 'ended'
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)

    # Relationships
    owner = db.relationship('User', backref=db.backref('conferences', lazy='dynamic'))
    participants = db.relationship('ConferenceParticipant', backref='conference', lazy='dynamic',
                                   order_by='ConferenceParticipant.joined_at')

    def __repr__(self):
        return f'<Conference {self.conference_name} ({self.conference_type})>'

    def to_dict(self, include_participants=False):
        """Convert conference to dictionary."""
        data = {
            'id': self.id,
            'conferenceName': self.conference_name,
            'conferenceType': self.conference_type,
            'ownerUserId': self.owner_user_id,
            'ownerAiAgent': self.owner_ai_agent,
            'queueId': self.queue_id,
            'status': self.status,
            'createdAt': self.created_at.isoformat() if self.created_at else None,
            'endedAt': self.ended_at.isoformat() if self.ended_at else None,
        }

        if include_participants:
            data['participants'] = [p.to_dict() for p in self.participants.filter_by(status='active').all()]

        return data

    def end_conference(self):
        """End the conference."""
        self.status = 'ended'
        self.ended_at = datetime.utcnow()
        # End all active participants
        for participant in self.participants.filter_by(status='active').all():
            participant.leave()

    @classmethod
    def get_by_name(cls, conference_name):
        """Get a conference by its name."""
        return db.session.query(cls).filter_by(conference_name=conference_name).first()

    @classmethod
    def get_active_by_name(cls, conference_name):
        """Get an active conference by its name."""
        return db.session.query(cls).filter_by(
            conference_name=conference_name,
            status='active'
        ).first()

    @classmethod
    def _revive_or_create(cls, conference_name, **defaults):
        """Get-by-name (any status) and revive if ended, otherwise insert.

        ``get_active_by_name`` returns None for an 'ended' row, but
        ``conference_name`` has a unique index without a status filter, so
        inserting after that lookup raises UniqueViolation the second time a
        name is used. These names (per-agent, per-AI, per-queue) are reused
        across calls, so the existing row is revived instead.
        """
        existing = cls.get_by_name(conference_name)
        if existing:
            if existing.status != 'active':
                existing.status = 'active'
                existing.ended_at = None
                db.session.flush()
            return existing
        conference = cls(conference_name=conference_name, status='active', **defaults)
        db.session.add(conference)
        db.session.flush()
        return conference

    def get_active_participant_count(self):
        """Get the count of active participants."""
        return self.participants.filter_by(status='active').count()

    def get_customer_participant(self):
        """Get the customer participant if one exists."""
        return self.participants.filter_by(
            participant_type='customer',
            status='active'
        ).first()

    def get_agent_participant(self):
        """Get the agent participant if one exists."""
        return self.participants.filter_by(
            participant_type='agent',
            status='active'
        ).first()

    @classmethod
    def create_interaction_conference(cls, call_id, queue_id=None, agent_user_id=None):
        """
        Create a conference for a specific customer interaction.

        Conferences are created on demand when a customer is routed to an
        agent; agents do not sit idle in persistent conferences.

        Args:
            call_id: The SignalWire call ID for this interaction
            queue_id: Optional queue the call came from (sales, support, etc.)
            agent_user_id: Optional agent being assigned to this interaction

        Returns:
            Conference: The newly created interaction conference
        """
        conference_name = f'interaction-{call_id}'

        # One row per call, reopened when the call comes back to a conference
        # (a return to the queue or a transfer ends the first one). The name
        # is unique, so inserting a second row for an ended one would fail.
        existing = cls.get_by_name(conference_name)
        if existing:
            if existing.status != 'active':
                existing.status = 'active'
                existing.ended_at = None
                db.session.flush()
            return existing

        # Tenancy: the flush-time stamper can't derive a workspace from
        # this row (call_id is a SignalWire sid string, not an FK), so it
        # would quarantine every interaction conference to the default
        # workspace and conference-keyed emits would miss the visitor.
        # Resolve the owning Call row explicitly.
        workspace_id = None
        try:
            from app.models.call import Call
            owning_call = Call.find_by_sid(call_id)
            if owning_call is not None:
                workspace_id = owning_call.workspace_id
        except Exception:
            workspace_id = None

        conference = cls(
            conference_name=conference_name,
            conference_type='interaction',
            call_id=call_id,
            queue_id=queue_id,
            owner_user_id=agent_user_id,
            status='active',
            workspace_id=workspace_id,
        )
        db.session.add(conference)
        db.session.flush()  # Get the ID

        return conference

    @classmethod
    def get_by_call_id(cls, call_id):
        """Get an active interaction conference by call ID."""
        return db.session.query(cls).filter_by(
            call_id=call_id,
            status='active'
        ).first()
