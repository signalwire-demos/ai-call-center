"""Blind transfer of a live conference call to a named agent.

The interaction conference ends when the handling agent leaves (their member
joins with ``end_on_exit``), and the caller's own SWML then fetches
/api/queues/after-conference. That fetch already rejoins a caller whose call
is ``assigned`` to an agent (queue_dispatch.after_conference_swml), which is
exactly a blind transfer. So a transfer is:

1. the target agent is reserved (busy, atomically: two transfers can't land
   on one person) and the call claimed for them (``assigned``, their id);
2. the transferring agent's browser hangs up, which ends the conference;
3. the caller's after-conference fetch rejoins them to a fresh instance of
   the same conference, and only then is the target offered the call
   (``offer_transfer_once``), marked as a transfer with the note. Offered
   earlier, a quick Accept could join the old conference just before it
   ended under them.

Recovery:
- the transferring agent's line never hangs up (no after-conference fetch
  within HANGUP_GRACE_SECONDS): the call goes back to them. Only if it
  really didn't: when their line's leave from the conference was seen, there
  is no one to give it back to, and a caller who hasn't fetched since is gone;
- the target doesn't answer: like any offer (app/services/call_offers.py),
  it is withdrawn, the call re-queued for anyone and the target put on Break;
- the caller's leg died with the conference: the survival check the
  conference leave webhook schedules (queue_dispatch._return_verify) closes it.

Between steps 2 and 3 the call is ``assigned`` with nobody on it, which the
conference leave webhook and the browser's end-of-leg status write would
otherwise read as the call ending. The marker below (``call_transfer:{sid}``)
is how they tell a transfer from an abandon; it only counts while the call is
still assigned to the transfer's target.
"""
import json
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# Long enough to outlive any transfer; transfer_pending also requires the
# call to still be assigned to the target, so a stale marker counts for
# nothing.
TRANSFER_MARKER_TTL_SECONDS = 60 * 60
TRANSFER_NOTE_MAX_CHARS = 300
TRANSFER_TARGET_ROLES = ('agent', 'supervisor', 'admin')
# The transferring agent's hangup ends the conference within a second or
# two; the caller's after-conference fetch follows.
HANGUP_GRACE_SECONDS = 20


def transfer_marker_key(call_sid):
    return f"call_transfer:{call_sid}"


def _offered_key(call_sid):
    return f"call_transfer_offered:{call_sid}"


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def mark_transfer(call, *, to_user, from_user, note):
    redis_client = _redis()
    if redis_client is None:
        raise RuntimeError('Transfer needs Redis.')
    redis_client.delete(_offered_key(call.signalwire_call_sid))
    redis_client.set(transfer_marker_key(call.signalwire_call_sid), json.dumps({
        'to': to_user.id,
        'from': from_user.id,
        'from_name': getattr(from_user, 'name', None) or from_user.email,
        'note': note,
    }), ex=TRANSFER_MARKER_TTL_SECONDS)


def _marker(call):
    redis_client = _redis()
    if redis_client is None:
        return None
    try:
        raw = redis_client.get(transfer_marker_key(call.signalwire_call_sid))
        marker = json.loads(raw) if raw else None
    except Exception as e:
        logger.warning(f"transfer: marker read failed for {call.signalwire_call_sid}: {e}")
        return None
    return marker if isinstance(marker, dict) else None


def transfer_pending(call):
    """True while ``call`` is between agents in a transfer: assigned to the
    target, who hasn't joined yet. False when unsure (no Redis), which keeps
    the pre-transfer behaviour for everything else."""
    if call is None or call.status != 'assigned' or not call.assigned_agent_id:
        return False
    marker = _marker(call)
    return bool(marker) and marker.get('to') == call.assigned_agent_id


def reserve_agent(qs, agent_id, call_sid):
    """Mark ``agent_id`` busy on ``call_sid`` if, and only if, they are
    available right now (QueueService.reserve_agent, atomic): two transfers,
    or a transfer and a dispatch, can't both land on one person."""
    return qs.reserve_agent(str(agent_id), call_sid)


def release_agent(qs, agent_id, call_sid):
    """Undo a reservation: available again, unless they've since moved on to
    another call."""
    state = qs.get_agent_status(str(agent_id)) or {}
    if state.get('status') == 'busy' and state.get('current_call_id') == call_sid:
        qs.set_agent_status(str(agent_id), 'available')


def offer_transfer_once(call):
    """Offer a pending transfer to its target, once: called from the caller's
    after-conference fetch, when the old conference is over. Starts the
    target's answer timer."""
    if not transfer_pending(call):
        return False
    redis_client = _redis()
    sid = call.signalwire_call_sid
    try:
        if not redis_client.set(_offered_key(sid), '1', nx=True, ex=TRANSFER_MARKER_TTL_SECONDS):
            return False
    except Exception as e:
        logger.warning(f"transfer: offer claim failed for {sid}: {e}")
        return False
    marker = _marker(call) or {}

    # The transferring agent's leg is gone with the conference: their leg,
    # membership and talk time end here, not at the request (their line
    # might not have hung up, and then the call goes back to them).
    original = marker.get('from')
    if original:
        try:
            _close_original_leg(call, original)
        except Exception as e:
            from app import db
            db.session.rollback()
            logger.warning(f"transfer {sid}: closing agent {original}'s leg failed: {e}")

    from app.models import User
    from app.services.queue_dispatch import emit_call_assignment_to_agent
    # Unscoped by id: this runs in the call's workspace_context (the
    # after-conference fetch), and a platform-user agent (workspace NULL,
    # the clone-and-own case) is invisible there, and the offer would be
    # skipped as "missing agent". The transfer endpoint already checked the
    # target belongs to the call's workspace.
    target = (User.query.execution_options(workspace_bypass=True)
              .filter_by(id=call.assigned_agent_id).first())
    try:
        context = json.loads(call.ai_context) if call.ai_context else {}
    except (ValueError, TypeError):
        context = {}
    emit_call_assignment_to_agent(
        call=call, agent=target, conference_name=call.conference_name,
        queue_slug=call.queue_id, context=context,
        transfer={'from': {'id': marker.get('from'), 'name': marker.get('from_name')},
                  'note': marker.get('note') or None},
    )
    release_transferring_agent(call)
    # The answer timer is the one every offer gets (call_offers.start_timer,
    # from emit_call_assignment_to_agent).
    return True


def _close_original_leg(call, agent_id):
    from app import db
    from app.api.call_control import _find_agent_participant
    from app.models import CallLeg, HandlingSegment
    from app.services.interaction_timeline import best_effort, finish_handling_segments
    leg = (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id)
           .filter(CallLeg.status.in_(('active', 'on_hold'))).first())
    if leg:
        leg.end_leg(reason='transferred')
    participant = _find_agent_participant(call, agent_id)
    if participant:
        participant.leave()
    best_effort(finish_handling_segments, call, HandlingSegment.PRIMARY_TYPES,
                agent_id=agent_id, reason='transferred')
    db.session.commit()


def transferring_agent(call):
    """The agent who started the transfer ``call`` is in the middle of, or
    None when no transfer is pending."""
    if not transfer_pending(call):
        return None
    return (_marker(call) or {}).get('from')


def release_transferring_agent(call):
    """Free the agent who started a transfer on ``call`` (their leg is gone:
    the offer went out, or the caller's leg died with the conference),
    unless they've moved on to another call."""
    marker = _marker(call) or {}
    original = marker.get('from')
    if not original:
        return
    from app.api.call_control import release_agent_after_return
    from app.services.queue_service import QueueService
    try:
        release_agent_after_return(QueueService(_redis(), workspace_id=call.workspace_id),
                                   original, call.signalwire_call_sid)
    except Exception as e:
        logger.warning(f"transfer {call.signalwire_call_sid}: could not free agent {original}: {e}")


def watch_transfer(call):
    """After the transfer response: if the transferring agent's line never
    hangs up, the caller never reaches after-conference and nobody is
    offered the call. Hand it back to them."""
    _schedule(_hangup_check, call.signalwire_call_sid, call.workspace_id, call.assigned_agent_id)


def _schedule(task, sid, workspace_id, target_id):
    from flask import current_app
    from app import socketio
    app = current_app._get_current_object()
    socketio.start_background_task(task, app, sid, workspace_id, target_id)


def _hangup_check(app, sid, workspace_id, target_id):
    from app import db, socketio
    from app.models import Call
    from app.tenancy import workspace_context
    with app.app_context():
        socketio.sleep(HANGUP_GRACE_SECONDS)
        with workspace_context(workspace_id):
            call = Call.find_by_sid(sid)
            if call is None or call.assigned_agent_id != target_id or not transfer_pending(call):
                return
            left_at = _transferring_agent_left_at(call)
            if left_at is not None:
                _caller_lost_between_agents(sid, target_id, left_at)
                return
            # Take the offer's one-time key: either the offer went out (and
            # this does nothing) or it never will (offer_transfer_once's
            # claim on the same key fails), never both.
            try:
                if not _redis().set(_offered_key(sid), 'handed_back', nx=True,
                                    ex=TRANSFER_MARKER_TTL_SECONDS):
                    return
            except Exception:
                return
            try:
                _hand_back(call, target_id)
            except Exception as e:
                db.session.rollback()
                logger.error(f"transfer {sid}: hand-back failed: {e}")


def _transferring_agent_left_at(call):
    """When the transferring agent's line left the conference (its leave
    event, conferences._note_member_left), or None: still there, or not
    known (then the hand-back goes ahead)."""
    from app.api.conferences import member_left_key
    from app.models import CallLeg
    original = (_marker(call) or {}).get('from')
    if not original:
        return None
    leg = (CallLeg.query
           .filter(CallLeg.call_id == call.id, CallLeg.user_id == original,
                   CallLeg.leg_type == 'human_agent', CallLeg.ended_at.is_(None),
                   CallLeg.signalwire_sid.isnot(None))
           .order_by(CallLeg.leg_number.desc()).first())
    if leg is None:
        return None
    try:
        raw = _redis().get(member_left_key(leg.signalwire_sid))
        return float(raw) if raw else None
    except Exception as e:
        logger.warning(f"transfer {call.signalwire_call_sid}: could not read whether agent {original} left: {e}")
        return None


def _caller_lost_between_agents(sid, target_id, left_at):
    """The transferring agent's line left at ``left_at`` and the offer never
    went out: the conference ended under the caller, whose leg should have
    fetched its next document then (that fetch makes the offer). Gone, unless
    it fetched since. (Normally the caller's own conference leave closes such
    a call first, caller_presence; this covers that event not arriving.)"""
    import time
    from app import db, socketio
    from app.models import Call
    from app.services import caller_presence
    wait = left_at + caller_presence.LEAVE_GRACE_SECONDS - time.time()
    if wait > 0:
        socketio.sleep(wait)
        db.session.expire_all()
    call = Call.find_by_sid(sid)
    if call is None or call.assigned_agent_id != target_id or not transfer_pending(call):
        return
    if caller_presence.fetched_since(sid, left_at) is not False:
        return  # it fetched (the offer is that fetch's), or we can't tell
    try:
        # The offer's one-time key, so a fetch arriving after all can't
        # offer the target a caller we're closing.
        if not _redis().set(_offered_key(sid), 'caller_lost', nx=True, ex=TRANSFER_MARKER_TTL_SECONDS):
            return
    except Exception:
        return
    release_transferring_agent(call)
    caller_presence.caller_gone(call, 'the conference ended under them mid-transfer and they never came back')


def _hand_back(call, target_id):
    """The transfer didn't happen (the transferring agent is still on the
    line): the call is theirs again and the target is free. Their leg,
    membership and talk time were never closed (that waits for the offer),
    so only the assignment moves back."""
    from sqlalchemy import text
    from app import db
    from app.services.callcenter_socketio import emit_call_event, emit_call_update
    from app.services.queue_service import QueueService

    marker = _marker(call) or {}
    original = marker.get('from')
    if not original:
        return
    # Conditional, like the offer timeout: only if the transfer still stands.
    moved = db.session.execute(text(
        "UPDATE calls SET assigned_agent_id = :original, status = 'active' "
        "WHERE id = :id AND assigned_agent_id = :target AND status = 'assigned' RETURNING id"
    ), {'original': original, 'id': call.id, 'target': target_id}).fetchone()
    if not moved:
        db.session.rollback()
        return
    db.session.commit()
    db.session.refresh(call)
    # Back with the original agent: translation is theirs to need again.
    try:
        from app.models import User
        from app.services.call_language import flag_translation_if_mismatched
        flag_translation_if_mismatched(
            call, User.query.execution_options(workspace_bypass=True).filter_by(id=original).first())
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"transfer {call.signalwire_call_sid}: translation not re-decided on hand-back: {e}")
    _redis().delete(transfer_marker_key(call.signalwire_call_sid))
    qs = QueueService(_redis(), workspace_id=call.workspace_id)
    release_agent(qs, target_id, call.signalwire_call_sid)
    try:
        qs.set_agent_status(str(original), 'busy', current_call_id=call.signalwire_call_sid)
    except Exception as e:
        logger.warning(f"transfer {call.signalwire_call_sid}: could not mark {original} busy: {e}")
    emit_call_update(call)
    emit_call_event(call.id, 'transfer', {'action': 'handed_back'}, call.signalwire_call_sid)
    logger.warning(f"transfer {call.signalwire_call_sid}: the line never hung up; back to agent {original}")


def workspace_users(call):
    """A User query for the call's workspace, with platform users (no
    workspace) read as the default workspace's, the way dispatch reads them
    (queue_service push-dispatch).

    It runs past the request's own workspace filter, which gets both kinds
    of requester wrong: a workspace-bound agent's requests are filtered to
    their workspace, which drops platform users even on a default-workspace
    call, and a platform user's requests aren't filtered at all, so they see
    every workspace's users."""
    from sqlalchemy import or_
    from app.models import User
    from app.tenancy import DEFAULT_WORKSPACE_ID

    ws = call.workspace_id or DEFAULT_WORKSPACE_ID
    in_workspace = User.workspace_id == ws
    if ws == DEFAULT_WORKSPACE_ID:
        in_workspace = or_(in_workspace, User.workspace_id.is_(None))
    return User.query.execution_options(workspace_bypass=True).filter(in_workspace)


def transfer_targets(call, requester):
    """The call's workspace's other agents, each with whether they can take
    it now (online and free), available first."""
    from app.models import User
    from app.services.agent_presence import status_through
    from app.services.call_offers import ringing
    from app.services.queue_service import QueueService

    users = (workspace_users(call)
             .filter(User.is_active.is_(True), User.id != requester.id,
                     User.role.in_(TRANSFER_TARGET_ROLES))
             .order_by(User.name, User.email)
             .all())
    qs = QueueService(_redis(), workspace_id=call.workspace_id)
    agents = []
    for user in users:
        try:
            status = status_through(qs, user.id)
        except Exception:
            status = 'offline'
        agents.append({
            'id': user.id,
            'name': user.name or user.email,
            'status': status,
            # Being rung for a backup or an escalation: the transfer's
            # reservation would refuse them.
            'available': (status == 'available' and bool(user.signalwire_address)
                          and not ringing(user.id)),
        })
    agents.sort(key=lambda a: not a['available'])
    return agents
