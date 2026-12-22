from datetime import datetime
import logging
from app import db
from app.tenancy import WorkspaceScoped
import json


logger = logging.getLogger(__name__)


def _call_capabilities(call) -> list:
    """Return the string list of capabilities for this call.

    Wraps ``app.services.call_transport.capabilities`` with import-local
    safety: serialization shouldn't fail when capability lookup errors, so
    fall back to an empty list and let the UI hide everything optional.
    """
    try:
        from app.services import call_transport
        return [c.value for c in call_transport.capabilities(call)]
    except Exception:
        return []


def _estimated_cost(call):
    """Estimated platform cost in USD, None until the call has a
    duration. Same import-local guard as capabilities: serialization never
    fails on the estimator."""
    try:
        from app.services import cost_service
        return cost_service.estimate_cost_total(call)
    except Exception:
        return None


class Call(WorkspaceScoped, db.Model):
    """Call model to track SignalWire calls."""

    __tablename__ = 'calls'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    # Tenancy: denormalized owning workspace (hot path: attribution, list
    # filters, emit routing must not join through users). Backfilled from
    # user_id; auto-stamped at flush from context or the owning user.
    workspace_id = db.Column(
        db.Integer, db.ForeignKey('workspaces.id'), nullable=False, index=True,
    )
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    contact_id = db.Column(db.Integer, db.ForeignKey('contacts.id'), nullable=True, index=True)  # Link to contact (customer)
    signalwire_call_sid = db.Column(db.String(255), unique=True, index=True)  # Holds the SignalWire call_id ("SID" in the name is Twilio's term)
    from_number = db.Column(db.String(255))  # Caller's phone number (inbound calls)
    destination = db.Column(db.String(255), nullable=False)  # Number called (our SignalWire number for inbound, or number we called for outbound)
    destination_type = db.Column(db.String(20), nullable=False)  # 'phone' or 'sip'
    direction = db.Column(db.String(10), default='outbound')  # 'inbound' or 'outbound'
    handler_type = db.Column(db.String(10), default='human')  # 'human' or 'ai'
    ai_agent_name = db.Column(db.String(100), nullable=True)  # Name of AI agent if handler_type='ai'
    status = db.Column(db.String(50), default='initiated')
    transcription_active = db.Column(db.Boolean, default=False, nullable=False)
    recording_url = db.Column(db.Text)  # URL to the recording
    # Clips from the agent's Record button, in order: [{url, at}]
    # (webhooks.record_status). recording_url is the call's one recording.
    recording_clips = db.Column(db.JSON, nullable=True)
    summary = db.Column(db.Text)  # AI-generated summary
    duration = db.Column(db.Integer)  # Duration in seconds
    sentiment_score = db.Column(db.Float, nullable=True)  # -1.0 to 1.0
    ai_context = db.Column(db.Text, nullable=True)  # JSON: context from AI (goal, extracted info, etc.)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    answered_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)

    # Queue tracking fields
    queue_id = db.Column(db.String(50), nullable=True, index=True)  # Which queue (sales, support, etc.)
    assigned_agent_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)  # Agent assigned to handle
    assigned_at = db.Column(db.DateTime, nullable=True)  # When agent was notified
    conference_name = db.Column(db.String(255), nullable=True)  # Interaction conference name (null until the call reaches a queue)

    # Call transport, set once at ingress in call_transport.build_ingress_swml.
    # 'conference' is the one transport; a row that says 'bridge' is served
    # as conference.
    transport = db.Column(
        db.String(20), default='conference', nullable=False,
        server_default='conference',
    )

    # Translation fields: set by AI receptionist + queue router, used at conference join
    caller_language = db.Column(db.String(20), nullable=True)  # BCP-47 (e.g. "es-ES")
    needs_translation = db.Column(db.Boolean, default=False, nullable=False)

    # Wrap-up fields: set by the human agent (or supervisor) once the call ends.
    # `summary` and `ai_context` above are AI-generated; these columns are the agent's record.
    disposition_code = db.Column(db.String(50), nullable=True)  # e.g. "resolved", "callback-scheduled"
    agent_notes = db.Column(db.Text, nullable=True)  # free-text wrap-up notes
    wrapped_up_at = db.Column(db.DateTime, nullable=True)  # timestamp the wrap-up was finalized
    # Provenance of the current wrap-up values: 'ai' when auto-filled from the
    # post-prompt report, 'agent' once a human edits/saves. Drives the
    # "Captured by AI" badge explicitly, instead of inferring it from wrapped_up_at.
    wrap_up_source = db.Column(db.String(10), nullable=True)

    # Technical ending classification: how the call ended, distinct from
    # disposition_code (the agent's business outcome). Computed deterministically
    # on call end (see compute_end_reason). Drives the call-history status chip.
    #   abandoned_in_queue:   caller hung up before reaching anyone
    #   callback_scheduled:   hold timeout; we took the caller off hold and put
    #                         them on the callback list (queue_dispatch.py).
    #                         Set before the call ends (the release's own
    #                         claim) and kept by the teardown; compute_end_reason
    #                         never yields it.
    #   hold_ceiling:         released at the hold ceiling with the queue's cap
    #                         off: no callback. Set before the end, like
    #                         callback_scheduled.
    #   missed:               agent was assigned but the call never connected
    #   premature_disconnect: connected but dropped almost immediately (<10s)
    #   caller_hangup:        connected, caller ended the call (per hangup_direction)
    #   agent_hangup:         connected, agent ended the call (per hangup_direction)
    #   completed:            connected, normal length, hangup direction unknown
    #   failed:               call failed (carrier / setup error)
    end_reason = db.Column(db.String(40), nullable=True)

    # Who ended the call first: 'caller', 'agent', or NULL (unknown). Sourced
    # from (1) the frontend signalling explicitly when the agent presses the
    # hangup button, or (2) SignalWire's call-state 'ended' payload field
    # `hangup_disposition` (caller/callee). Used by compute_end_reason to
    # emit caller_hangup vs agent_hangup chips.
    hangup_direction = db.Column(db.String(20), nullable=True)

    # When the end-of-call teardown ran (call_watchdog.reap_call). Its claim:
    # several paths can tear one call down at once, and only the one that
    # sets this does. Not the same as the call having ended; some paths end
    # the status alone.
    teardown_completed_at = db.Column(db.DateTime, nullable=True)

    # Return-to-queue tracking. Increments each time an agent bounces this
    # call back to the queue router via the "Return to queue" action. The
    # SLA clock is not reset (the caller's wait time is their wait time
    # regardless of how many agents touched them); these fields are purely
    # for analytics + the soft-cap-at-2 forced-escalation check.
    return_count = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    last_return_reason = db.Column(db.String(50), nullable=True)

    # Relationships
    transcriptions = db.relationship('Transcription', backref='call', lazy='dynamic', cascade='all, delete-orphan')
    webhook_events = db.relationship('WebhookEvent', backref='call', lazy='dynamic', cascade='all, delete-orphan')
    queue_attempts = db.relationship(
        'QueueAttempt', backref='call', lazy='dynamic', cascade='all, delete-orphan',
    )
    handling_segments = db.relationship(
        'HandlingSegment', backref='call', lazy='dynamic', cascade='all, delete-orphan',
    )

    def __repr__(self):
        return f'<Call {self.signalwire_call_sid}>'

    @property
    def ai_context_dict(self):
        """Get AI context as a dict."""
        if not self.ai_context:
            return {}
        try:
            return json.loads(self.ai_context)
        except (json.JSONDecodeError, TypeError):
            return {}

    @ai_context_dict.setter
    def ai_context_dict(self, value):
        """Set AI context from a dict."""
        self.ai_context = json.dumps(value) if value else None

    # Urgency timeout in seconds: if assigned but not accepted within this time, mark as urgent
    URGENCY_TIMEOUT_SECONDS = 30

    @property
    def is_urgent(self):
        """Check if call needs urgent attention.

        A call is urgent if:
        - Status is 'assigned' and agent hasn't accepted within URGENCY_TIMEOUT_SECONDS
        - Or status is explicitly 'urgent'
        """
        if self.status == 'urgent':
            return True
        if self.status == 'assigned' and self.assigned_at:
            elapsed = (datetime.utcnow() - self.assigned_at).total_seconds()
            return elapsed > self.URGENCY_TIMEOUT_SECONDS
        return False

    QUEUED_STATUSES = ('waiting', 'queued', 'assigned')

    @property
    def customer_number(self):
        """The customer's number: who called in, or whom we called. On a call we
        placed (agent or AI outbound, a callback) from_number is our own."""
        return self.destination if self.direction == 'outbound' else self.from_number

    def resolve_handler_id(self):
        """The human currently holding this call, by the most reliable evidence.

        ``assigned_agent_id`` is the normal answer, but it is NULL on a call a
        human took over from the AI: initiate_takeover records the handler as an
        active human CallLeg and on ``call.user_id`` instead. Anything keyed only
        on assigned_agent_id would treat a taken-over call as unowned, letting a
        different supervisor requeue a caller out from under the agent who is
        actually talking to them.
        """
        if self.assigned_agent_id:
            return self.assigned_agent_id

        from app.models import CallLeg
        leg = (
            CallLeg.query
            .filter_by(call_id=self.id, leg_type='human_agent', ended_at=None)
            .filter(CallLeg.user_id.isnot(None))
            .order_by(CallLeg.leg_number.desc())
            .first()
        )
        if leg is not None:
            return leg.user_id
        return self.user_id

    @property
    def wait_time_seconds(self):
        """How long a queued caller has waited for a person: every queue stay
        summed (interaction_timeline.queue_wait, the hold cap's clock). Not
        the call's age, which counts the AI conversation and time talking to
        an agent. 0 for a call that isn't queued. It costs a query."""
        if self.status not in self.QUEUED_STATUSES:
            return 0
        return self._waited_seconds(self._queue_wait_parts())

    def _queue_wait_parts(self):
        try:
            from app.services.interaction_timeline import queue_wait
            return queue_wait(self)
        except Exception:
            return None

    def _waited_seconds(self, parts):
        if parts is not None:
            from app.services.interaction_timeline import summed_wait
            return summed_wait(parts)
        # No stays recorded (the timeline write failed): the call's age, the
        # same fallback the queue list's clock takes.
        if not self.created_at:
            return 0
        return int((datetime.utcnow() - self.created_at).total_seconds())

    @property
    def queue_status(self):
        """Get the effective queue status (accounts for urgency timeout)."""
        if self.status in ('waiting', 'assigned'):
            if self.is_urgent:
                return 'urgent'
        return self.status

    def to_dict(self, include_contact=True):
        """Convert call to dictionary.

        The contact rides along by default, so a call list can show a known
        caller's name instead of the bare number, including on calls still
        with the AI.
        """
        data = {
            'id': self.id,
            'userId': self.user_id,
            'contactId': self.contact_id,
            'signalwireCallSid': self.signalwire_call_sid,
            'fromNumber': self.from_number,
            'destination': self.destination,
            'destinationType': self.destination_type,
            'direction': self.direction,
            'handlerType': self.handler_type,
            'aiAgentName': self.ai_agent_name,
            'status': self.status,
            'queue_status': self.queue_status,  # Effective status with urgency
            'is_urgent': self.is_urgent,
            'transcriptionActive': self.transcription_active,
            'recordingUrl': self.recording_url,
            'recordingClips': self.recording_clips or [],
            'summary': self.summary,
            'duration': self.duration,
            'estimatedCost': _estimated_cost(self),
            'sentimentScore': self.sentiment_score,
            'aiContext': self.ai_context_dict,
            'createdAt': self.created_at.isoformat() if self.created_at else None,
            'answeredAt': self.answered_at.isoformat() if self.answered_at else None,
            'endedAt': self.ended_at.isoformat() if self.ended_at else None,
            # Queue tracking
            'queue_id': self.queue_id,
            'assigned_agent_id': self.assigned_agent_id,
            # Who may hold, transfer or return it (the call-control gates):
            # a backup or an escalated supervisor on the same call is not
            # them, and their page hides those controls. Set while someone
            # can be on the call in its conference.
            'handler_agent_id': (
                self.resolve_handler_id()
                if self.conference_name and self.status not in self.TERMINAL_STATUSES
                and self.status not in ('waiting', 'queued')
                else None
            ),
            'assigned_at': self.assigned_at.isoformat() if self.assigned_at else None,
            'conference_name': self.conference_name,
            'transport': self.transport or 'conference',
            # Capability set for this call's transport. Frontend uses it to
            # gate which control-panel buttons render.
            # Source of truth lives in app.services.call_transport.<impl>.capabilities;
            # shipping it on every Call payload means a new capability lights
            # up in the UI as soon as the backend declares it.
            'capabilities': sorted(_call_capabilities(self)),
            'wait_time_seconds': 0,  # a queued call's is set below
            'caller_language': self.caller_language,
            'needs_translation': self.needs_translation,
            # Wrap-up
            'dispositionCode': self.disposition_code,
            'agentNotes': self.agent_notes,
            'wrappedUpAt': self.wrapped_up_at.isoformat() if self.wrapped_up_at else None,
            'wrapUpSource': self.wrap_up_source,
            # Technical ending classification (how it ended)
            'endReason': self.end_reason,
            'hangupDirection': self.hangup_direction,
            # Return-to-queue counters. UI uses returnCount > 1
            # as a supervisor-review flag, and the soft-cap-at-2 logic in
            # the return endpoint uses it to force escalation.
            'returnCount': self.return_count or 0,
            'lastReturnReason': self.last_return_reason,
        }

        if include_contact and self.contact:
            data['contact'] = self.contact.to_dict_minimal()

        # The hold cap's clock (interaction_timeline.queue_wait): time spent
        # waiting for a person, which the queue view ticks and counts the
        # callback down on. Queued calls only: it costs a query.
        if self.status in self.QUEUED_STATUSES:
            parts = self._queue_wait_parts()
            data['wait_time_seconds'] = self._waited_seconds(parts)
            if parts is not None:
                earlier, open_since = parts
                data['queue_wait_earlier_seconds'] = earlier
                data['queue_wait_since'] = open_since.isoformat() if open_since else None

        return data

    @classmethod
    def find_by_sid(cls, call_sid):
        """Find call by SignalWire call_id (despite the method name, we search by call_id not SID)."""
        return db.session.query(cls).filter_by(signalwire_call_sid=call_sid).first()

    @classmethod
    def find_by_user(cls, user_id):
        """Find all calls for a user."""
        return db.session.query(cls).filter_by(user_id=user_id).order_by(cls.created_at.desc()).all()

    def compute_end_reason(self, pre_status=None):
        """Deterministic classification of how this call ended.

        Pure read of the call's own fields; safe to call repeatedly. Returns
        one of the end_reason codes documented on the column.

        ``pre_status`` is the status the call held just before it went
        terminal, when the caller knows it (update_status passes it; the
        watchdog computes before flipping so its self.status is already the
        pre-end status). Queue-death classification keys off it: a caller
        parked 'waiting' when the call died abandoned the queue, however
        long the AI talked to them beforehand.
        """
        if self.status == 'failed':
            return 'failed'

        answered = self.answered_at is not None
        had_agent = self.assigned_agent_id is not None
        duration = self.duration or 0

        # Died while parked for a human: the AI conversation before the
        # queue doesn't change that the queue is where we lost them. Without
        # this, stamping answered_at for AI-handled calls would flip genuine
        # queue abandons to 'completed'.
        if (pre_status or self.status) in ('waiting', 'queued', 'pending', 'assigned'):
            return 'missed' if had_agent else 'abandoned_in_queue'

        if not answered and duration == 0:
            # Never carried audio. Was an agent already on the hook (missed
            # pickup) or did the caller bail before anyone was assigned?
            return 'missed' if had_agent else 'abandoned_in_queue'

        if duration and duration < 10:
            return 'premature_disconnect'

        # Connected and ran a normal length: refine by who hung up if we
        # know. Falls back to 'completed' when direction is unknown.
        if had_agent and self.hangup_direction == 'agent':
            return 'agent_hangup'
        if self.hangup_direction == 'caller':
            return 'caller_hangup'
        return 'completed'

    # Terminal statuses: any of these means the call is over and gets
    # end_reason stamped. Centralized so the webhook / watchdog / agent-end
    # paths all behave the same way.
    TERMINAL_STATUSES = ('ended', 'completed', 'failed')

    def update_status(self, status, end_reason=None):
        """Update call status and set timestamps.

        On transition to a terminal status (ended/completed/failed), also
        stamps end_reason (the technical ending classification) and seals
        ended_at + duration. Callers that already know the reason (e.g.
        the enter_queue status webhook seeing a 'timeout') can pass it in;
        otherwise it's computed from the call's fields.
        """
        previous_status = self.status
        self.status = status
        if status in ('answered', 'ai_active') and not self.answered_at:
            # 'ai_active' counts as answered: the SWML already ran `answer`
            # and the AI is conversing. Inbound relay_script calls never get
            # a call-state webhook (see call_watchdog docstring), so without
            # this stamp an AI-handled call would keep answered_at=NULL: its
            # duration would never be sealed, and compute_end_reason's
            # "never carried audio" branch would label a clean AI-only call
            # 'abandoned_in_queue'. The interaction_timeline's ai_active
            # handling-segment path also expects answered_at to be set by now.
            self.answered_at = datetime.utcnow()
        elif status in self.TERMINAL_STATUSES and not self.ended_at:
            self.ended_at = datetime.utcnow()
            if self.answered_at:
                delta = self.ended_at - self.answered_at
                self.duration = int(delta.total_seconds())
        if status in self.TERMINAL_STATUSES and not self.end_reason:
            self.end_reason = end_reason or self.compute_end_reason(
                pre_status=previous_status
            )

        # A savepoint keeps analytics failures from blocking live call control
        # while successful writes still commit atomically with the outer state
        # change. This also makes a rolling app/schema deployment survivable.
        try:
            from app.services.interaction_timeline import record_status_transition
            with db.session.begin_nested():
                record_status_transition(self, previous_status, status)
        except Exception as exc:
            logger.warning(
                "Could not record call %s status timeline (%s -> %s): %s",
                self.id, previous_status, status, exc,
            )

def live_call_claim_guard(prefix: str = 'term'):
    """SQL fragment + binds asserting a call row is still live.

    Returned as (fragment, binds) for use inside an atomic
    ``UPDATE calls ... WHERE`` claim. Defined once because the two
    dispatch claims are otherwise literal copies of each other, and a
    guard that lives in two places is a guard that ends up in one.
    """
    binds = {
        '%s%d' % (prefix, i): status
        for i, status in enumerate(Call.TERMINAL_STATUSES)
    }
    placeholders = ', '.join(':%s' % k for k in binds)
    # end_reason set on a live call means it is being released at the hold
    # cap or ceiling (queue_dispatch._claim_release): the caller is hearing
    # goodbye and is about to be hung up, so nobody may claim them.
    fragment = (
        'AND ended_at IS NULL AND end_reason IS NULL '
        'AND status NOT IN (%s) ' % placeholders
    )
    return fragment, binds
