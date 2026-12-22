"""Taking over a call from the AI.

A supervisor watching a caller talk to the AI can step in. Nothing commits
when the join token is minted: committing before the supervisor's line has
connected would leave the AI talking on a call the system thinks is human
whenever the dial fails, and would let two supervisors take one call. Nor
is the supervisor bridged straight to the caller's leg (``connect`` to
``call:<id>``, which works but isn't documented): outside a conference the
call never goes active, has no assigned agent, can't be held, transferred
or recorded, and nothing closes it when the caller hangs up.

It goes the way an answered queue call does:
- ``claim``: one supervisor at a time (the others are told who has it), and
  a join token for the call's interaction conference;
- the supervisor's line joins the conference; only that join, reported by
  the conference itself, ``commit``s the takeover: the call becomes theirs
  and active, and the caller is moved out of the AI into the conference
  (``calling.transfer``, as the Answer does; the AI session ends with it);
- a dial that never connects changes nothing: the AI goes on and the claim
  lapses.
From then on it is an ordinary human call in its conference.
"""
import json
import logging
import uuid

logger = logging.getLogger(__name__)

# Statuses of a call still with the AI.
AI_STATUSES = ('ai_active', 'answered')
# How long a claim waits for the supervisor's line (the join token lives as
# long: prepare-join's).
CLAIM_SECONDS = 120


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def _claim_key(call_sid):
    return f"takeover:{call_sid}"


def with_the_ai(call):
    return (call is not None and call.ended_at is None and call.handler_type == 'ai'
            and call.status in AI_STATUSES)


def pending(call_sid):
    """The user id a takeover of this call is waiting on, or None."""
    redis_client = _redis()
    try:
        raw = redis_client.get(_claim_key(call_sid)) if redis_client is not None else None
        return int(raw) if raw else None
    except Exception:
        return None


def conference_name_for(call):
    return call.conference_name or f"interaction-{call.signalwire_call_sid}"


def claim(call, user):
    """Claim the takeover of ``call`` for ``user`` and mint the join token
    for its conference. Returns ``(join, holder)``: ``join`` is
    ``{token, dial_address, conference_name}``, or None with ``holder`` the
    user id of whoever already has it."""
    import os
    redis_client = _redis()
    if redis_client is None:
        raise RuntimeError('Redis not available')
    key = _claim_key(call.signalwire_call_sid)
    if not redis_client.set(key, str(user.id), nx=True, ex=CLAIM_SECONDS):
        holder = pending(call.signalwire_call_sid)
        if holder != user.id:
            return None, holder
        redis_client.set(key, str(user.id), ex=CLAIM_SECONDS)  # the same supervisor again
    conference_name = conference_name_for(call)
    token = str(uuid.uuid4())
    redis_client.setex(f"conference_join:{token}", CLAIM_SECONDS, json.dumps({
        'agent_id': user.id, 'conf': conference_name, 'call_id': call.id, 'type': 'takeover',
    }))
    resource = os.getenv('AGENT_CONFERENCE_RESOURCE', '/public/agent-conference-swml')
    return {
        'token': token,
        'dial_address': f"{resource}?token={token}",
        'conference_name': conference_name,
    }, None


def _joining_key(call_id):
    return f"takeover_joining:{call_id}"


def _text(raw):
    return raw.decode() if isinstance(raw, bytes) else raw


def admit_join(call_id, token):
    """A line asks to join the call's conference with a takeover token. The
    first token to ask is admitted, as often as it asks (SignalWire fetches
    the document more than once per dial); another token for the same call,
    a second tab of the same supervisor, is turned away before it enters.
    Refused once it had joined (commit), it was hung up as a member whose
    leaving ends the conference, ending the call the first tab had just
    taken over."""
    redis_client = _redis()
    if redis_client is None or call_id is None or not token:
        return True
    key = _joining_key(call_id)
    try:
        if redis_client.set(key, token, nx=True, ex=CLAIM_SECONDS):
            return True
        current = _text(redis_client.get(key))
    except Exception as e:
        logger.warning(f"takeover: could not check the join of call {call_id}: {e}")
        return True
    return current is None or current == token


def cancel(call_sid, user_id, call_id=None, token=None):
    """The supervisor's dial failed or was abandoned: let go of the claim
    (nothing else was changed). Only the claim's holder can, and not while a
    line with another token is the one joining (admit_join): another tab of
    theirs still holds it. A cancel naming no token can't say it's that line."""
    redis_client = _redis()
    try:
        if redis_client is None or pending(call_sid) != int(user_id):
            return
        if call_id is not None:
            joining = _text(redis_client.get(_joining_key(call_id)))
            if joining and joining != token:
                return
            if joining:
                redis_client.delete(_joining_key(call_id))
        redis_client.delete(_claim_key(call_sid))
    except Exception as e:
        logger.warning(f"takeover: could not release the claim on {call_sid}: {e}")


def _let_go(call, user_id):
    """A takeover that failed after its line joined: ``user_id``'s claim and
    its joining line both go, so a retry is admitted."""
    redis_client = _redis()
    try:
        if redis_client is None or pending(call.signalwire_call_sid) != int(user_id):
            return
        redis_client.delete(_joining_key(call.id))
        redis_client.delete(_claim_key(call.signalwire_call_sid))
    except Exception as e:
        logger.warning(f"takeover: could not release the claim on {call.signalwire_call_sid}: {e}")


def commit(call, agent_id, leg_sid, conference_name, base_url):
    """The supervisor's line is in the conference: the takeover happens now.
    Under the call's row lock, and only while the call is still with the AI
    and the claim is theirs; otherwise their line is hung up (nothing to
    take over: the caller hung up, or the call went elsewhere meanwhile).
    Returns whether the call was taken over."""
    from datetime import datetime
    from app import db
    from app.models import Call, CallLeg, Conference
    from app.services.queue_dispatch import bring_caller_to_agent
    from app.services.queue_service import QueueService

    sid = call.signalwire_call_sid
    holder = pending(sid)
    call = Call.query.filter_by(id=call.id).with_for_update().populate_existing().one()
    if (call.assigned_agent_id == agent_id and call.handler_type == 'human' and call.ended_at is None
            and CallLeg.query.filter_by(call_id=call.id, signalwire_sid=leg_sid, status='active').first()):
        # The same join reported again: already theirs. (Hanging up here
        # would end the conference, their member ends it on exit.)
        db.session.rollback()
        return True
    if holder != agent_id or not with_the_ai(call):
        db.session.rollback()
        logger.warning(f"takeover of call {call.id} by {agent_id} not committed "
                       f"(claim={holder}, status={call.status}, handler={call.handler_type}); "
                       f"hanging up their leg")
        _hang_up(leg_sid)
        return False

    now = datetime.utcnow()
    prior_status, prior_conference = call.status, call.conference_name
    ai_legs = CallLeg.query.filter_by(call_id=call.id, leg_type='ai_agent', ended_at=None).all()
    for leg in ai_legs:
        leg.end_leg(reason='agent_takeover')
    number = (db.session.query(db.func.max(CallLeg.leg_number)).filter_by(call_id=call.id).scalar() or 0) + 1
    db.session.add(CallLeg(call_id=call.id, leg_type='human_agent', leg_number=number, user_id=agent_id,
                           conference_name=conference_name, signalwire_sid=leg_sid, status='active',
                           started_at=now, transition_reason='takeover'))
    call.conference_name = conference_name
    call.handler_type = 'human'
    call.assigned_agent_id = agent_id
    call.assigned_at = now
    if not call.answered_at:
        call.answered_at = now
    call.update_status('active')
    # The caller may not speak the supervisor's language: translation starts
    # at the caller's join if so (conferences._maybe_start_live_translate).
    from app.models import User
    from app.services.call_language import flag_translation_if_mismatched
    flag_translation_if_mismatched(
        call, User.query.execution_options(workspace_bypass=True).filter_by(id=agent_id).first())
    db.session.commit()

    try:
        if not Conference.get_active_by_name(conference_name):
            Conference.create_interaction_conference(call_id=sid, queue_id=call.queue_id,
                                                     agent_user_id=agent_id)
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"takeover {call.id}: conference row not created (non-fatal): {e}")

    agent_was = None
    try:
        from app.services.redis_service import get_redis_client
        qs = QueueService(get_redis_client(), workspace_id=call.workspace_id)
        agent_was = qs.get_agent_status(str(agent_id)) or {}
        qs.set_agent_status(str(agent_id), 'busy', current_call_id=sid)
    except Exception as e:
        logger.warning(f"takeover {call.id}: could not mark agent {agent_id} busy: {e}")

    # Out of the AI, into the conference (the AI session ends with the move).
    # Unlike a holding caller, one with the AI fetches nothing that would
    # bring them in later: a move that fails twice gives the call back.
    if not (bring_caller_to_agent(call, base_url) or bring_caller_to_agent(call, base_url)):
        _give_back(call, agent_id, leg_sid, (prior_status, prior_conference),
                   [leg.id for leg in ai_legs], agent_was)
        return False
    redis_client = _redis()
    try:
        if redis_client is not None:
            redis_client.delete(_claim_key(sid))
    except Exception:
        pass

    from app.services.callcenter_socketio import emit_call_event, emit_call_update
    emit_call_update(call)
    emit_call_event(call.id, 'transfer', {'action': 'takeover', 'agent_id': agent_id}, sid)
    logger.info(f"takeover: call {call.id} taken over by agent {agent_id}")
    return True


def _give_back(call, agent_id, leg_sid, prior, ai_leg_ids, agent_was):
    """The caller couldn't be moved out of the AI: the AI still has them, so
    the call goes back to how it was, the supervisor to what they were, and
    their line (alone in the conference) is hung up."""
    from app import db
    from app.models import Call, CallLeg
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    logger.error(f"takeover of call {call.id} by {agent_id}: the caller couldn't be moved; the AI keeps the call")
    try:
        call = Call.query.filter_by(id=call.id).with_for_update().populate_existing().one()
        for leg in CallLeg.query.filter_by(call_id=call.id, signalwire_sid=leg_sid, leg_type='human_agent').all():
            leg.end_leg(reason='takeover_failed')
        # Only while the call is still this takeover: one the caller hung up
        # on meanwhile (or that went elsewhere) keeps what happened to it.
        if (call.ended_at is None and call.status not in Call.TERMINAL_STATUSES
                and call.assigned_agent_id == agent_id and call.handler_type == 'human'):
            for leg in CallLeg.query.filter(CallLeg.id.in_(ai_leg_ids)).all():
                leg.status, leg.ended_at = 'active', None
            call.handler_type = 'ai'
            call.assigned_agent_id = None
            call.assigned_at = None
            call.conference_name = prior[1]
            call.update_status(prior[0])
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error(f"takeover {call.id}: could not give the call back to the AI: {e}")
    try:
        was = agent_was or {}
        QueueService(get_redis_client(), workspace_id=call.workspace_id).set_agent_status(
            str(agent_id), was.get('status') or 'offline', current_call_id=was.get('current_call_id'))
    except Exception as e:
        logger.warning(f"takeover {call.id}: could not restore agent {agent_id}'s status: {e}")
    _let_go(call, agent_id)
    _hang_up(leg_sid)
    from app.services.callcenter_socketio import emit_call_update
    emit_call_update(call)


def _hang_up(leg_sid):
    try:
        from app.services.signalwire_api import get_signalwire_api
        get_signalwire_api().end_call(leg_sid)
    except Exception as e:
        logger.warning(f"takeover: could not hang up leg {leg_sid}: {e}")
