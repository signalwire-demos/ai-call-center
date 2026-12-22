"""The life of an offer: the incoming-call banner an agent is shown.

An offer is the call assigned to an agent (status 'assigned') and a
``call_assignment`` event to their browser(s). An offer must end without the
agent too: otherwise an agent who stepped away keeps the banner and the
caller waits on them until the watchdog reaps the call 15 minutes later, and
a banner left up after the call was answered in another tab or had ended
lets a late click join an empty conference. So:
- every offer has a timer (``OFFER_TIMEOUT_SECONDS``). Unanswered, the call goes
  back to its queue for someone else and the agent is put on Break: an
  agent who doesn't answer isn't at their desk, so nothing more is offered to
  them until they come back (the standard "redirect on no answer").
  Clicking Answer (``mark_answering``, at prepare-join) holds the timer
  off while the line connects;
- the banner is withdrawn from all of the agent's tabs whenever the offer
  ends some other way (``withdraw``): declined, answered in another tab,
  timed out, or the call ended or went to someone else;
- conferences.prepare_join refuses to join a call that has ended or is no
  longer this agent's.

Backup and escalation requests (call_control) ring a second person into a call
that already has its agent; their offers expire and are withdrawn the same
way, but nothing is re-queued.
"""
import logging

logger = logging.getLogger(__name__)

OFFER_TIMEOUT_SECONDS = 25
# Accept to media: prepare-join, the SDK dial and the join usually take a few
# seconds; this is how long an Answer click holds an expiring offer open.
ANSWERING_GRACE_SECONDS = 30
# The agent's line is up and the pre-join briefing is playing (their browser
# says so); the call goes active only when the line joins the conference
# after it. This much more for the briefing, before an Answer that never
# joined is given up on and the caller put back in line.
BRIEFING_ALLOWANCE_SECONDS = 90


# Each offer has an id: the current one per (call, agent) is in
# ``offer_current:{sid}:{agent}``, and an Answer marks that id. A timer acts
# only on its own offer, so an earlier timer can't expire a later ring of the
# same agent for the same call, and an earlier Answer can't hold it open.
OFFER_KEY_TTL_SECONDS = 60 * 60


def _current_key(call_sid, agent_id):
    return f"offer_current:{call_sid}:{agent_id}"


def _answered_key(offer_id):
    return f"offer_answered:{offer_id}"


def _connected_key(offer_id):
    return f"offer_connected:{offer_id}"


# A backup or escalation ring doesn't reserve its agent (their status can be
# anything; a supervisor often isn't taking queue calls at all), so this marks
# them as rung until it's answered, turned down or expired: dispatch, a
# transfer and another ring pass them by meanwhile, so a queue offer can't
# land on a ringing agent and replace the ring on their screen.
RING_HOLD_SECONDS = OFFER_TIMEOUT_SECONDS + ANSWERING_GRACE_SECONDS + 10


def _ringing_key(agent_id):
    return f"ringing:{agent_id}"


def ringing(agent_id):
    """Whether a backup or escalation ring is waiting on this agent."""
    redis_client = _redis()
    try:
        return bool(redis_client and redis_client.exists(_ringing_key(agent_id)))
    except Exception:
        return False


def _end_ring(agent_id, call_sid):
    redis_client = _redis()
    try:
        if redis_client is not None and redis_client.get(_ringing_key(agent_id)) == call_sid:
            redis_client.delete(_ringing_key(agent_id))
    except Exception as e:
        logger.warning(f"offer: could not clear the ring of agent {agent_id}: {e}")


def decline_ring(call, agent_id):
    """The agent turned down a backup or escalation ring into ``call``:
    close the leg waiting for them and take the ring down now, not when it
    expires. Returns whether there was such a ring."""
    from app import db
    from app.models import CallLeg
    leg = (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id, status='connecting')
           .filter(CallLeg.leg_type.in_(('backup', 'supervisor')))
           .order_by(CallLeg.id.desc()).first())
    if leg is None:
        return False
    leg.end_leg(reason='declined')
    db.session.commit()
    _end_ring(agent_id, call.signalwire_call_sid)
    withdraw(agent_id, call.id, 'declined')
    return True


# Who may join a call as backup or escalation, and how: only the person a
# ring is waiting on (its leg, still 'connecting'; a decline or expiry closes
# it), and an escalation joins as the whisper escalate decided, gated on
# can_whisper, not as the joining page asks. Taking either from the request
# would let anyone signed in join any call, coach audio included.
RING_LEG_TYPES = {'backup': 'backup', 'escalation': 'supervisor'}


def decline_offer(call, agent_id):
    """``agent_id`` turned down what they were offered on ``call`` (the
    banner's Decline): a backup or escalation ring into someone else's call
    ends now, and a call offered to them goes back to its queue
    (queue_dispatch.requeue_declined_offer). Returns 'ring' or 'requeued',
    or None when nothing on the call is offered to them any more: a late or
    retried Decline leaves a newer agent's assignment alone."""
    agent_id = int(agent_id)
    if call.assigned_agent_id != agent_id:
        return 'ring' if decline_ring(call, agent_id) else None
    from app.services.queue_dispatch import requeue_declined_offer
    return 'requeued' if requeue_declined_offer(call, agent_id) else None


def standing_ring(call, agent_id, join_type):
    """The leg of the ring that lets ``agent_id`` join ``call`` as
    ``join_type`` ('backup' or 'escalation'), or None."""
    from app.models import CallLeg
    leg_type = RING_LEG_TYPES.get(join_type)
    if leg_type is None:
        return None
    return (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id, leg_type=leg_type,
                                    status='connecting')
            .order_by(CallLeg.id.desc()).first())


def _join_shape_key(leg_id):
    return f"ring_join_shape:{leg_id}"


def note_join_shape(leg_id, *, whisper_mode, agent_call_sid=None):
    """Record how the ring that opened leg ``leg_id`` joins. False when it
    couldn't be recorded: nobody could then answer that ring."""
    import json
    redis_client = _redis()
    try:
        if redis_client is None:
            return False
        redis_client.setex(_join_shape_key(leg_id), OFFER_KEY_TTL_SECONDS, json.dumps({
            'whisper_mode': bool(whisper_mode), 'agent_call_sid': agent_call_sid,
        }))
        return True
    except Exception as e:
        logger.warning(f"offer: could not record how ring leg {leg_id} joins: {e}")
        return False


def join_shape(leg_id):
    """What note_join_shape recorded for the ring of leg ``leg_id``, or None."""
    import json
    redis_client = _redis()
    try:
        raw = redis_client.get(_join_shape_key(leg_id)) if redis_client is not None else None
        return json.loads(raw) if raw else None
    except Exception as e:
        logger.warning(f"offer: could not read how ring leg {leg_id} joins: {e}")
        return None


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def withdraw(agent_id, call_db_id, reason):
    """Take the banner for ``call_db_id`` down in every tab of ``agent_id``.
    ``reason``: answered (in another tab), declined, unanswered, ended,
    reassigned."""
    from app import socketio
    try:
        socketio.emit('call_assignment_withdrawn', {'call_db_id': call_db_id, 'reason': reason},
                      room=str(agent_id))
    except Exception as e:
        logger.warning(f"offer withdraw emit failed for agent {agent_id}, call {call_db_id}: {e}")


def _offer_id(redis_client, call_sid, agent_id):
    """The agent's current offer of this call (start_timer makes one for each
    offer and each Take). With none recorded (Redis lost it), the Answer
    stands as its own offer, so the caller's next hold fetch joins them even
    if the move into the conference didn't land."""
    key = _current_key(call_sid, agent_id)
    offer_id = redis_client.get(key)
    if not offer_id:
        import uuid
        offer_id = uuid.uuid4().hex[:16]
        redis_client.set(key, offer_id, ex=OFFER_KEY_TTL_SECONDS)
    return offer_id


def claim_answer(call, agent_id, client_id):
    """Only one of the agent's tabs answers an offer. The first Answer claims
    it for its page (``client_id``, one per page load); an Answer from
    another tab would join the call a second time, as a member whose leaving
    ends it, and is refused. The same page may try again. True when this
    page holds the claim (or it can't be checked: Redis down)."""
    redis_client = _redis()
    if redis_client is None or not call.signalwire_call_sid:
        return True
    page = str(client_id or 'page')
    try:
        offer_id = _offer_id(redis_client, call.signalwire_call_sid, agent_id)
        key = f"offer_claim:{offer_id}"
        if redis_client.set(key, page, nx=True, ex=OFFER_KEY_TTL_SECONDS):
            return True
        return redis_client.get(key) == page
    except Exception as e:
        logger.warning(f"offer: could not claim the Answer of call {call.id}: {e}")
        return True


def answered_on_page(call, agent_id, client_id):
    """Whether ``client_id``'s page holds this agent's Answer of ``call``
    (claim_answer): True or False, or None when there's no claim to go by
    (Redis down, or a join that doesn't claim: a takeover, a backup)."""
    redis_client = _redis()
    if redis_client is None or not call.signalwire_call_sid:
        return None
    try:
        offer_id = redis_client.get(_current_key(call.signalwire_call_sid, agent_id))
        holder = redis_client.get(f"offer_claim:{offer_id}") if offer_id else None
    except Exception as e:
        logger.warning(f"offer: could not read the Answer claim of call {call.id}: {e}")
        return None
    if not holder:
        return None
    return holder == str(client_id or 'page')


def mark_answering(call, agent_id):
    """The agent clicked Answer (prepare-join). A queue offer then gets
    ANSWERING_GRACE_SECONDS more for the line to connect; a backup/escalation
    ring is never withdrawn (their leg doesn't show the join, so this is the
    record that they answered)."""
    redis_client = _redis()
    if redis_client is None or not call.signalwire_call_sid:
        return
    try:
        offer_id = _offer_id(redis_client, call.signalwire_call_sid, agent_id)
        redis_client.set(_answered_key(offer_id), '1', ex=OFFER_KEY_TTL_SECONDS)
        if redis_client.get(_ringing_key(agent_id)) == call.signalwire_call_sid:
            # A ring answered: held only while their line connects (their
            # page reports them busy once it's on the call).
            redis_client.expire(_ringing_key(agent_id), ANSWERING_GRACE_SECONDS)
    except Exception as e:
        logger.warning(f"offer: could not mark call {call.id} as being answered: {e}")


def mark_connected(call, agent_id):
    """The agent's line to an offer they answered is up (their browser's
    dial answered); the pre-join briefing plays before it joins."""
    redis_client = _redis()
    if redis_client is None or not call.signalwire_call_sid:
        return
    try:
        offer_id = _offer_id(redis_client, call.signalwire_call_sid, agent_id)
        redis_client.set(_connected_key(offer_id), '1', ex=OFFER_KEY_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"offer: could not mark call {call.id}'s line as connected: {e}")


def _connected(offer_id):
    redis_client = _redis()
    try:
        return bool(redis_client and redis_client.get(_connected_key(offer_id)))
    except Exception:
        return False


def start_timer(call, agent_id, kind='queue'):
    """Expire this offer if it isn't answered. ``kind``: 'queue' (a call
    assigned to the agent: re-queued on expiry) or 'join' (backup /
    escalation into a live call: only withdrawn)."""
    import uuid
    from flask import current_app
    from app import socketio
    offer_id = uuid.uuid4().hex[:16]
    redis_client = _redis()
    if redis_client is not None and call.signalwire_call_sid:
        try:
            redis_client.set(_current_key(call.signalwire_call_sid, agent_id), offer_id,
                             ex=OFFER_KEY_TTL_SECONDS)
            if kind == 'join':
                redis_client.set(_ringing_key(agent_id), call.signalwire_call_sid,
                                 ex=RING_HOLD_SECONDS)
        except Exception as e:
            logger.warning(f"offer: could not record offer {offer_id} for call {call.id}: {e}")
    try:
        app = current_app._get_current_object()
        socketio.start_background_task(_expire, app, call.signalwire_call_sid, call.id, call.workspace_id,
                                       int(agent_id), kind, offer_id)
    except Exception as e:
        logger.warning(f"offer: could not start the timer for call {call.id}: {e}")


def _answered(offer_id):
    redis_client = _redis()
    try:
        return bool(redis_client and redis_client.get(_answered_key(offer_id)))
    except Exception:
        return False


def offer_answered(call):
    """The agent ``call`` is assigned to has clicked Answer on their current
    offer of it (so the caller should be in the conference, not holding)."""
    if call is None or not call.assigned_agent_id or not call.signalwire_call_sid:
        return False
    redis_client = _redis()
    try:
        offer_id = redis_client.get(_current_key(call.signalwire_call_sid, call.assigned_agent_id)) \
            if redis_client else None
    except Exception:
        return False
    return bool(offer_id) and _answered(offer_id)


def _superseded(sid, agent_id, offer_id):
    """A newer offer of this call to this agent has replaced this one."""
    redis_client = _redis()
    try:
        current = redis_client.get(_current_key(sid, agent_id)) if redis_client else None
    except Exception:
        return False
    return current is not None and current != offer_id


def _expire(app, sid, call_db_id, workspace_id, agent_id, kind, offer_id=None):
    from app import db, socketio
    from app.models import Call
    from app.tenancy import workspace_context
    with app.app_context():
        socketio.sleep(OFFER_TIMEOUT_SECONDS)
        if _superseded(sid, agent_id, offer_id):
            return
        if offer_id and _answered(offer_id):
            if kind == 'join':
                return
            # Their line is connecting: give it time. Still not connected
            # after that (the join failed), the offer expires below.
            socketio.sleep(ANSWERING_GRACE_SECONDS)
            if _superseded(sid, agent_id, offer_id):
                return
            # The line is up, its briefing playing: more time, or a long
            # briefing runs past the grace and the caller is re-queued from
            # under the agent.
            if _connected(offer_id):
                socketio.sleep(BRIEFING_ALLOWANCE_SECONDS)
                if _superseded(sid, agent_id, offer_id):
                    return
        with workspace_context(workspace_id):
            call = Call.find_by_sid(sid) if sid else None
            if call is None:
                return
            try:
                if kind == 'join':
                    _expire_join(call, agent_id)
                else:
                    _expire_queue_offer(call, agent_id)
            except Exception as e:
                db.session.rollback()
                logger.error(f"offer expiry failed for call {call_db_id}, agent {agent_id}: {e}")


def _expire_queue_offer(call, agent_id):
    from app.services.callcenter_socketio import emit_call_event
    from app.services.queue_dispatch import requeue_declined_offer
    if call.assigned_agent_id != agent_id or call.status != 'assigned':
        return  # answered, declined, or moved on
    # Conditional: if they answered as the timer ran out, nothing changes.
    if not requeue_declined_offer(call, agent_id, reason='unanswered', agent_next_status='break'):
        return
    from app import socketio
    from app.models import User
    socketio.emit('agent_status', {'status': 'break', 'user_id': agent_id, 'reason': 'missed_offer'},
                  room=str(agent_id))
    agent = (User.query.execution_options(workspace_bypass=True).filter_by(id=agent_id).first())
    emit_call_event(call.id, 'offer', {
        'action': 'unanswered', 'agent': (agent.name or agent.email) if agent else None,
    }, call.signalwire_call_sid)
    logger.warning(f"offer of call {call.id} to agent {agent_id} went unanswered; re-queued, agent on Break")


def _expire_join(call, agent_id):
    """A backup/escalation ring nobody answered (no Answer click): withdraw
    it and close the leg that was waiting for them."""
    from app import db
    from app.models import CallLeg
    _end_ring(agent_id, call.signalwire_call_sid)
    leg = (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id, status='connecting')
           .order_by(CallLeg.id.desc()).first())
    if leg is None:
        return
    leg.end_leg(reason='unanswered')
    db.session.commit()
    withdraw(agent_id, call.id, 'unanswered')
