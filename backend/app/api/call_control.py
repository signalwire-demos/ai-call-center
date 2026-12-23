"""
Call Control API Blueprint
Real-time call manipulation endpoints: hold, record, play, transfer, monitor, backup, escalate.
"""

from flask import Blueprint, request, jsonify
from app import db, socketio
from app.utils.errors import safe_error
from app.models.call import Call
from app.models.call_leg import CallLeg
from app.models import User
from app.models.user import SUPERVISORY_ROLES
from app.utils.decorators import require_auth, require_permission, require_role
from app.utils.rate_limit import rate_limit
from app.services.signalwire_api import get_signalwire_api
from app.services.redis_service import get_redis_client
from app.utils.url_utils import get_base_url, signed_tap_stream_url
from contextlib import contextmanager
from datetime import datetime
import logging
import json
import os
import uuid

logger = logging.getLogger(__name__)

# Call states in which an agent is genuinely occupied. Used when deciding
# whether a Redis status that disagrees with the call being returned is stale
# drift (free the agent) or a newer real assignment (leave them busy).
ACTIVE_AGENT_CALL_STATUSES = ('assigned', 'active', 'answered', 'on_hold')

# How long the `translate:<call_id>` marker lives. It has to outlast the call,
# because it is what /translate/status reports and what the restart path
# checks: expiring mid-call makes an actively translating call read as
# inactive, and a restart attempt then skips the stop-before-start the SWML
# docs require. Sized to call_watchdog's 4h tolerance for an active call,
# the longest a call is expected to exist at all.
TRANSLATE_STATE_TTL_SECONDS = 4 * 60 * 60


def resolve_call_handler_id(call):
    """The human currently holding this call (Call.resolve_handler_id)."""
    return call.resolve_handler_id()


def release_agent_after_return(qs, released_agent_id, returning_sid) -> bool:
    """Free an agent whose call was handed on (returned to queue,
    transferred), unless they have since been given a different live call.
    Returns True when the agent was freed.

    Freed into wrap-up, as at a call's end (agent_presence.start_wrap_up).
    Set straight to available, dispatch would offer them the next caller
    while they were still finishing this one, and a missed offer would put
    them on Break.

    Two failure modes sit on either side of this. Freeing only when Redis
    still tracks this call means any drift (a missed status write, a Redis
    restart, a takeover) leaves the agent marked busy with no call, invisible
    to dispatch for the rest of their shift. Freeing unconditionally is the
    opposite error: between two overlapping returns the agent can already have
    been dispatched a new call, and clearing that hands them a second one.

    So the DB arbitrates. A tracked call that is still live and still assigned
    to this agent is authoritative and they stay busy; anything else is stale
    and they go back to available.
    """
    agent_state = qs.get_agent_status(str(released_agent_id))
    tracked = (agent_state or {}).get('current_call_id')

    if tracked and tracked != returning_sid:
        other = Call.find_by_sid(tracked)
        if (other is not None
                and other.assigned_agent_id == released_agent_id
                and other.ended_at is None
                and other.status in ACTIVE_AGENT_CALL_STATUSES):
            logger.info(
                f"return_to_queue: agent {released_agent_id} is already on call "
                f"{tracked} (status={other.status}): leaving them busy"
            )
            return False
        logger.warning(
            f"return_to_queue: agent {released_agent_id} Redis status tracked "
            f"stale call {tracked!r} while returning {returning_sid!r}: "
            "freeing anyway"
        )

    from app.services.agent_presence import start_wrap_up
    start_wrap_up(released_agent_id, returning_sid, qs=qs)
    return True

call_control_bp = Blueprint('call_control', __name__)


# ==================== Helpers ====================

def find_call(call_id):
    """Find a call by database ID or SignalWire call SID."""
    try:
        call = Call.query.get(int(call_id))
        if call:
            return call
    except (ValueError, TypeError):
        pass
    return Call.find_by_sid(str(call_id))


def emit_call_event(call_id, event_type, data, call_sid=None):
    """Proxy to the central emit_call_event in callcenter_socketio."""
    from app.services.callcenter_socketio import emit_call_event as _emit_event
    _emit_event(call_id, event_type, data, call_sid)


# ==================== Call Control Endpoints ====================

def _find_agent_participant(call, user_id):
    """Locate the current agent's ConferenceParticipant in the call's conference.

    Returns the ConferenceParticipant record whose call_sid we can mute/deaf,
    or None if the call isn't in a conference or the agent isn't a member yet.
    """
    if not call or not call.conference_name:
        return None
    from app.models.conference import Conference
    from app.models.conference_participant import ConferenceParticipant
    conf = Conference.get_active_by_name(call.conference_name)
    if not conf:
        return None
    return (
        db.session.query(ConferenceParticipant)
        .filter_by(
            conference_id=conf.id,
            participant_type='agent',
            participant_id=str(user_id),
            status='active',
        )
        .first()
    )


def _require_call_ownership(call, user):
    """Return (jsonify, status) tuple to abort the request, or None to allow.

    For call control endpoints that mutate call state or play media into
    the customer leg (play, hold, return-to-queue, etc.); @require_auth
    alone would let any logged-in user act on any agent's call by guessing
    the call_id. Allows the assigned agent, the call's initiator or
    attributed owner (call.user_id), and supervisors/admins.
    """
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    role = getattr(user, 'role', '') or ''
    if role in SUPERVISORY_ROLES:
        return None
    if call.assigned_agent_id == user.id:
        return None
    # The initiator or attributed owner counts too, matching the "initiated /
    # assigned" owner definition join_call and join_tap use. In demo mode
    # this lets a phone-verified visitor control their own inbound call
    # (demo_verify attributes it via call.user_id) while the AI is the
    # handling agent.
    if call.user_id == user.id:
        return None
    return jsonify({
        'error': "You don't have ownership of this call",
        'detail': (
            'Only the assigned agent (or a supervisor/admin) can mutate this '
            "call. If this is your call, your assignment may not have synced "
            "yet. Refresh and try again."
        ),
    }), 403


def _hold_payload(state):
    return {
        'on_hold': bool(state),
        'since': (state or {}).get('since'),
        'by': (state or {}).get('by'),
        'by_user_id': (state or {}).get('by_user_id'),
    }


@call_control_bp.route('/<call_id>/hold', methods=['GET'])
@require_auth
def hold_status(call_id):
    """Is the caller on hold? The call panel asks on load, so a reloaded page
    picks a hold back up instead of leaving the caller on music."""
    from app.services.call_hold import hold_state
    call = find_call(call_id)
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check
    return jsonify(_hold_payload(hold_state(call)))


@call_control_bp.route('/<call_id>/hold', methods=['POST'])
@require_auth
@rate_limit('call-hold', 30, 60)
def hold_call(call_id):
    """Put the caller on hold: hold music on their leg until /unhold.

    The agent's browser has already stopped sending and receiving audio on
    its leg when it calls this (CallFabricContext.holdCall), so the caller
    can't hear the agent whether or not the music plays. That is why only the
    agent on the call can hold it: a supervisor's request would play music
    over a live agent. See app/services/call_hold.py for why this is music
    and not a hold command (there is none for a call leg).

    Holding a call that is already on hold answers 200 without playing again.
    """
    from app.services.call_hold import HoldUncertain, HoldUnavailable, HOLD_PROMPT, place_on_hold
    call = find_call(call_id)
    user = request.current_user
    owner_check = _require_call_ownership(call, user)
    if owner_check:
        return owner_check
    handler_id = resolve_call_handler_id(call)
    if handler_id and handler_id != user.id:
        return jsonify({'error': 'Only the agent on the call can put it on hold.'}), 403
    if call.ended_at is not None:
        return jsonify({'error': 'This call has ended.'}), 409
    if call.handler_type == 'ai':
        return jsonify({'error': 'The AI is handling this call; there is no one to hold for.'}), 409
    if not call.signalwire_call_sid:
        return jsonify({'error': 'This call has no live leg to hold.'}), 409

    # A failure that knows nothing plays says so (on_hold false): the page
    # gives the agent their voice back only then, since a proxy's 502 or 504
    # says nothing about the music.
    try:
        state, started = place_on_hold(call, user)
    except HoldUnavailable as e:
        return jsonify({'error': str(e), 'on_hold': False}), 503
    except HoldUncertain as e:
        # The music may be playing: the call stays on hold, and the agent's
        # browser keeps its side silent (on_hold below) until Resume works.
        logger.error(f"Hold of call {call_id} uncertain: {e}")
        emit_call_event(call.id, 'hold', {
            'action': 'hold', 'agent': getattr(user, 'name', None) or user.email,
        }, call.signalwire_call_sid)
        from app.services.transcript_notes import add_note
        add_note(call, 'hold', HOLD_PROMPT, user)
        return jsonify({
            'error': "Couldn't confirm the hold music. The call is on hold; resume when you're ready.",
            'on_hold': True,
        }), 502
    except Exception as e:
        # place_on_hold raises only once nothing plays: it stops a play it
        # started before letting go (HoldUncertain above when it can't).
        logger.error(f"Failed to put call {call_id} on hold: {e}")
        response, status = safe_error("Couldn't start the hold music", e, 502)
        return jsonify({**response.get_json(), 'on_hold': False}), status

    if started:
        emit_call_event(call.id, 'hold', {
            'action': 'hold', 'agent': state['by'],
        }, call.signalwire_call_sid)
        # The prompt's text, so the transcript can tell its recurring
        # announcement from the agent speaking.
        from app.services.transcript_notes import add_note
        add_note(call, 'hold', HOLD_PROMPT, user)
    return jsonify({'success': True, 'call_id': call.id, **_hold_payload(state)})


@call_control_bp.route('/<call_id>/unhold', methods=['POST'])
@require_auth
@rate_limit('call-hold', 30, 60)
def unhold_call(call_id):
    """Take the caller off hold: stop the music. The agent's browser restores
    its audio only after this succeeds, so a failed stop leaves the agent on
    hold to try again rather than talking over the music.

    A supervisor may end a hold too (an agent whose browser went away would
    otherwise leave the caller on music). A call that isn't on hold answers
    200 with ``on_hold: false``.
    """
    from app.services.call_hold import HoldUnavailable, resume
    call = find_call(call_id)
    user = request.current_user
    owner_check = _require_call_ownership(call, user)
    if owner_check:
        return owner_check
    if not call.signalwire_call_sid:
        return jsonify(_hold_payload(None))

    try:
        ended = resume(call)
    except HoldUnavailable as e:
        # Not knowing is not "not on hold": the music may still be playing.
        logger.error(f"Unhold of call {call_id}: {e}")
        return jsonify({'error': "Couldn't check the hold. Try again in a moment.", 'on_hold': True}), 503
    except Exception as e:
        logger.error(f"Failed to take call {call_id} off hold: {e}")
        return safe_error("Couldn't stop the hold music", e, 502)

    if ended:
        agent = getattr(user, 'name', None) or user.email
        emit_call_event(call.id, 'hold', {
            'action': 'unhold', 'agent': agent,
        }, call.signalwire_call_sid)
        from app.services.transcript_notes import add_note
        add_note(call, 'unhold', 'Back from hold', user)
    return jsonify({'success': True, 'call_id': call.id, **_hold_payload(None)})


# Codes accepted for the mandatory `reason` field on return-to-queue. Making
# the agent pick a category supervisors can audit keeps the action from being
# used as "get rid of this caller". Kept tight: a new category needs a code
# change and a UI update.
RETURN_REASON_CODES = (
    'wrong-queue',       # caller belongs to a different queue
    'taking-break',      # agent stepping away (lunch / EOD)
    'cannot-resolve',    # agent can't solve this; needs different skill
    'caller-request',    # caller asked for someone else
    'other',             # falls back to other w/ free-text note in body
)


@call_control_bp.route('/<call_id>/return-to-queue', methods=['POST'])
@require_auth
@require_permission('can_return_to_queue')
def return_call_to_queue(call_id):
    """Bounce an accepted call back to queue routing.

    Fills the gap between Transfer (pick a specific target) and Hangup
    (end the call). Use cases: agent realised wrong queue, stepping away,
    can't resolve, caller asked for someone else.

    Flow:
      1. Soft cap at 2 returns: a third is refused, and the agent is told
         to escalate to a supervisor instead.
      2. Claim the return: Call.status='waiting', assigned_agent_id
         cleared, the target queue set, return_count incremented,
         last_return_reason saved.
      3. End the agent's CallLeg with reason='returned_to_queue:<reason>'
         (a real handoff, unlike hold, which keeps the leg).
      4. Free the agent into wrap-up (Break for 'taking-break').
      5. Re-enqueue the call in the target queue's zset with its priority
         and ai_context, so the next agent doesn't have to re-triage.
      6. Tell the frontend to SDK-hangup. The agent's conference member
         carries end_on_exit, so their exit ends the conference; the
         caller's leg then resumes its own SWML and fetches
         /api/queues/after-conference, which speaks the handoff
         announcement and drops them into the SWML hold cycle (position
         announcements, re-dispatch, hold cap). The waiting state must be
         committed before this response returns: the sdk_hangup it
         triggers is what makes the caller's leg fetch the decision.

    SLA: the caller's wait clock keeps running from when the call was
    received, however many agents touched it.

    Request body: ``{reason: str, target_queue_slug?: str, note?: str}``.
    reason must be in RETURN_REASON_CODES. target_queue_slug defaults to
    the call's current queue_id (the usual case: same queue, a different
    agent). note is free text, only stored when reason='other'.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    if not call.conference_name:
        return jsonify({'error': 'Call is not in a conference: return not supported'}), 400
    if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
        # From a stale or second tab: re-queueing an ended call would leave
        # an entry no one could ever take.
        return jsonify({'error': 'This call has ended.'}), 409

    # Ownership: the permission alone would let any agent with it return any
    # other agent's call by guessing the call_id. Same gate as /play.
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    # Beyond ownership, the requester must be the agent on the call.
    # _require_call_ownership also admits supervisors and admins, but every
    # teardown step below is written in terms of the requester: it ends their
    # CallLeg, removes their conference participant, and returns an
    # SDK-hangup instruction to their browser. A supervisor returning someone
    # else's call would tear down nothing and leave the agent connected, and
    # the release (which targets the handling agent) would mark that agent
    # available and hand them a second call while still talking to the
    # first caller.
    #
    # A remote return would need an agent-side teardown channel (a socket
    # instruction to drop their leg), which does not exist. Supervisors have
    # takeover, monitor, whisper and barge.
    #
    # Resolved rather than read straight off assigned_agent_id: that column is
    # NULL on a call a human took over from the AI, so a bare comparison
    # would skip this guard on exactly the calls a supervisor is most likely
    # to be looking at.
    handler_id = resolve_call_handler_id(call)
    if handler_id and handler_id != request.current_user.id:
        return jsonify({
            'error': 'Only the agent handling this call can return it to the '
                     'queue. Use takeover to move the call instead.'
        }), 403

    data = request.get_json() or {}
    reason = (data.get('reason') or '').strip()
    target_queue_slug = (data.get('target_queue_slug') or call.queue_id or '').strip()
    note = (data.get('note') or '').strip() or None

    if reason not in RETURN_REASON_CODES:
        return jsonify({
            'error': f'reason must be one of {list(RETURN_REASON_CODES)}'
        }), 400
    if not target_queue_slug:
        return jsonify({'error': 'target_queue_slug required (no queue on the call to default to)'}), 400
    if target_queue_slug != (call.queue_id or ''):
        # Another queue (the panel's queue picker): it must be a live queue
        # in this call's workspace, or the caller would wait in a queue no
        # agent can see.
        from app.models.queue import Queue
        if not Queue.query.filter_by(
            workspace_id=call.workspace_id, slug=target_queue_slug, is_active=True,
        ).first():
            return jsonify({'error': "That queue isn't available."}), 400

    # Soft cap: a third return on the same call escalates instead, so agents
    # can't bounce one caller back and forth. The count this request saw is
    # also what its claim below is conditional on.
    seen_returns = call.return_count or 0
    if seen_returns >= 2:
        return jsonify({
            'error': (
                'Soft cap reached: this call has already been returned twice. '
                'Escalate to supervisor instead of returning to the queue again.'
            ),
            'return_count': call.return_count,
            'must_escalate': True,
        }), 409

    user = request.current_user

    # A caller returned from hold: stop the music and drop the hold record,
    # so the next agent neither hears it nor inherits the hold. If it can't
    # be stopped, nothing has changed yet: the agent stays on hold.
    from app.services.call_hold import end_hold_for_handoff
    try:
        end_hold_for_handoff(call)
    except Exception as e:
        logger.error(f"return_to_queue {call_id}: could not end the hold: {e}")
        return jsonify({
            'error': "Couldn't stop the hold music, so the call wasn't returned. Try again.",
        }), 502

    try:
        # No announcement is sent from here. The caller hears the handoff
        # from their own SWML: when the agent's SDK hangup ends the
        # conference, the caller's leg fetches /api/queues/after-conference,
        # which speaks the announcement and re-enters the hold cycle.
        # Everything committed below must land before this request returns,
        # because the response is what triggers that hangup.

        # 0. Claim the return before anything else changes. Two submits at
        # once (a double click, two tabs) can both pass the checks above, and
        # each would count a return and queue the caller. One conditional
        # UPDATE on the count this request read means the second finds
        # nothing to claim.
        from sqlalchemy import text
        terminal = {f't{i}': s for i, s in enumerate(Call.TERMINAL_STATUSES)}
        claimed = db.session.execute(text(
            "UPDATE calls SET status = 'waiting', assigned_agent_id = NULL, assigned_at = NULL, "
            "handler_type = NULL, queue_id = :queue, return_count = COALESCE(return_count, 0) + 1, "
            "last_return_reason = :why "
            "WHERE id = :id AND COALESCE(return_count, 0) = :seen AND ended_at IS NULL "
            f"AND status NOT IN ({', '.join(':' + k for k in terminal)}) RETURNING id"
        ), {'id': call.id, 'seen': seen_returns, 'queue': target_queue_slug,
            'why': f'{reason}: {note}' if (reason == 'other' and note) else reason,
            **terminal}).fetchone()
        if not claimed:
            db.session.rollback()
            return jsonify({'error': 'This call was just returned to the queue.'}), 409
        db.session.refresh(call)

        # 1. End the agent's CallLeg: a real handoff, not a hold pause. The
        # reason records the intent for supervisor-side reporting.
        agent_leg = CallLeg.query.filter_by(
            call_id=call.id,
            user_id=user.id,
            status='active',
        ).first()
        # Or an on_hold leg, when the agent returns from hold.
        if not agent_leg:
            agent_leg = CallLeg.query.filter_by(
                call_id=call.id,
                user_id=user.id,
                status='on_hold',
            ).first()
        if agent_leg:
            agent_leg.end_leg(reason=f'returned_to_queue:{reason}')

        # 2. Mark the agent's ConferenceParticipant as 'left': this leave is
        # a teardown.
        agent_participant = _find_agent_participant(call, user.id)
        if agent_participant:
            agent_participant.leave()

        # 3. The claim above already set the call back to 'waiting'. Record
        # the return on the timeline. ai_context stays, so the next agent
        # sees the same collected context with no re-triage, and answered_at
        # stays, so the SLA clock runs from the original answer.
        try:
            context = json.loads(call.ai_context) if call.ai_context else {}
        except Exception:
            context = {}
        from app.services.interaction_timeline import best_effort, record_return_to_queue
        best_effort(
            record_return_to_queue,
            call, target_queue_slug,
            reason=reason,
            priority=context.get('priority', 5),
        )

        # Release the call's handler, or the requester when it has none. The
        # guard above already refuses anyone but the handler; naming the
        # handler here keeps the release from freeing the wrong agent and
        # leaving the real one busy with no call.
        released_agent_id = handler_id or user.id

        db.session.commit()

        # 4. Free the agent's Redis status, and keep this caller from being
        # offered straight back to them (the decline cooldown).
        try:
            from app.services.queue_service import QueueService
            qs = QueueService(get_redis_client(), workspace_id=call.workspace_id)
            freed = release_agent_after_return(
                qs, released_agent_id, call.signalwire_call_sid,
            )
            qs.mark_decline(str(released_agent_id), call.signalwire_call_sid)
            if freed and reason == 'taking-break':
                # "Taking a break - can't take this call": they're stepping
                # away, so Break, not wrap-up and then the next caller.
                from app.services.agent_presence import request_status
                request_status(released_agent_id, 'break')
            # 5. Re-enqueue with the AI-collected priority and context for
            # the next agent.
            qs.enqueue_call(
                call_id=call.signalwire_call_sid,
                queue_id=target_queue_slug,
                priority=context.get('priority', 5),
                context=context,
                caller_info={'number': call.customer_number, 'name': None},
            )
        except Exception as e:
            logger.error(f"return_to_queue {call_id}: queue re-enqueue failed: {e}")
            # Carry on: the agent is already off the call, and manual
            # recovery beats leaving them stuck busy.

        # 6. Notify dashboards. queue_update fires the assignment banner
        # for whoever's next and clears the call from the supervisor's
        # active-calls view, since it is waiting again.
        from app.services.callcenter_socketio import emit_call_update
        from app.services.ws_rooms import workspace_room
        emit_call_update(call)
        socketio.emit('queue_update', {
            'call': call.to_dict(include_contact=True),
            'queue_id': target_queue_slug,
            'action': 'added',
            'return_count': call.return_count,
            'last_return_reason': call.last_return_reason,
        }, room=workspace_room(call.workspace_id))
        emit_call_event(call.id, 'return_to_queue', {
            'agent': user.email,
            'reason': reason,
            'target_queue_slug': target_queue_slug,
            'return_count': call.return_count,
            'note': note,
        }, call.signalwire_call_sid)

        logger.info(
            f"Call {call.id} returned to queue '{target_queue_slug}' by "
            f"agent {user.id} (reason={reason}, return_count={call.return_count})"
        )

        return jsonify({
            'success': True,
            'call_id': call.id,
            'status': 'waiting',
            'queue_id': target_queue_slug,
            'return_count': call.return_count,
            'frontend_action': 'sdk_hangup',
        }), 200
    except Exception as e:
        logger.error(f"Failed to return call {call_id} to queue: {str(e)}")
        db.session.rollback()
        return safe_error('Failed to return call to queue', e, 500)


@call_control_bp.route('/<call_id>/transfer-targets', methods=['GET'])
@require_auth
def get_transfer_targets(call_id):
    """Where this call can go: the workspace's other agents (with whether
    each can take it now) and its active queues."""
    from app.models.queue import Queue
    from app.services.call_transfer import transfer_targets
    call = find_call(call_id)
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check
    queues = (Queue.query
              .filter_by(workspace_id=call.workspace_id, is_active=True)
              .order_by(Queue.display_name)
              .all())
    return jsonify({
        'agents': transfer_targets(call, request.current_user),
        'queues': [{'slug': q.slug, 'name': q.display_name} for q in queues],
        'current_queue': call.queue_id,
    })


@call_control_bp.route('/<call_id>/transfer', methods=['POST'])
@require_auth
@require_permission('can_return_to_queue')
@rate_limit('call-transfer', 20, 60)
def transfer_call(call_id):
    """Blind transfer to a named agent. Body: ``{agent_id, note?}``.

    The target is reserved and the call claimed for them; the response tells
    this agent's browser to hang up, which ends the conference and sends the
    caller, through /after-conference, back into the same conference, and
    only then is the target offered the call (marked as a transfer, with the
    note). See app/services/call_transfer.py, including what happens when a
    line doesn't hang up or an offer goes unanswered. A decline re-queues the
    call in its queue, so a call without one can't be transferred.
    Transferring to a queue is Return to queue with a target queue.

    Same handoff permission and handler rule as return-to-queue: only the
    agent on the call, whose leg this hangs up.
    """
    from app.services.call_hold import end_hold_for_handoff
    from app.services.call_transfer import (
        TRANSFER_NOTE_MAX_CHARS, TRANSFER_TARGET_ROLES, mark_transfer, release_agent,
        reserve_agent, watch_transfer, workspace_users,
    )
    from app.services.queue_service import QueueService

    call = find_call(call_id)
    user = request.current_user
    owner_check = _require_call_ownership(call, user)
    if owner_check:
        return owner_check
    handler_id = resolve_call_handler_id(call)
    if handler_id and handler_id != user.id:
        return jsonify({'error': 'Only the agent handling this call can transfer it.'}), 403
    if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
        return jsonify({'error': 'This call has ended.'}), 409
    if not call.conference_name:
        return jsonify({'error': "This call isn't in a conference, so it can't be transferred."}), 400
    if not call.queue_id:
        return jsonify({'error': "This call didn't come through a queue, so there's nowhere for it to go if they can't take it."}), 400

    data = request.get_json(silent=True) or {}
    try:
        target_id = int(data.get('agent_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Choose who to transfer to.'}), 400
    note = data.get('note')
    note = note.strip()[:TRANSFER_NOTE_MAX_CHARS] if isinstance(note, str) else ''

    target = workspace_users(call).filter(User.id == target_id).first()
    if (target is None or target.id == user.id or not target.is_active
            or target.role not in TRANSFER_TARGET_ROLES):
        return jsonify({'error': "That person can't take transfers."}), 400
    target_name = target.name or target.email
    if not target.signalwire_address:
        return jsonify({'error': f"{target_name} has no phone set up yet."}), 409
    redis_client = get_redis_client()
    if redis_client is None:
        return jsonify({'error': "Transfer isn't available right now."}), 503
    qs = QueueService(redis_client, workspace_id=call.workspace_id)
    from app.services.agent_presence import status_through
    if status_through(qs, target.id) != 'available':
        return jsonify({'error': f"{target_name} isn't available right now."}), 409
    from app.services.agent_sockets import has_browser
    if not has_browser(target.id):
        # Available on record, but no browser open to take it.
        from app.services.agent_presence import demote_browserless
        demote_browserless(target.id, qs=qs)
        return jsonify({'error': f"{target_name} isn't available right now."}), 409

    sid = call.signalwire_call_sid
    # Reserve the target first, atomically: two transfers (or a transfer and
    # a queue dispatch) must not both land on one person.
    try:
        reserved = reserve_agent(qs, target.id, sid)
    except Exception as e:
        return safe_error("Couldn't transfer the call", e, 503)
    if not reserved:
        return jsonify({'error': f"{target_name} isn't available right now."}), 409
    try:
        # Atomic: the call is still live and still this agent's (or a
        # taken-over call nobody holds by assignment).
        from sqlalchemy import text
        from app.models.call import live_call_claim_guard
        guard_sql, guard_binds = live_call_claim_guard()
        claimed = db.session.execute(text(
            "UPDATE calls SET assigned_agent_id = :to, assigned_at = :ts, status = 'assigned' "
            "WHERE id = :id AND (assigned_agent_id = :from OR assigned_agent_id IS NULL) "
            + guard_sql + "RETURNING id"
        ), {'to': target.id, 'ts': datetime.utcnow(), 'id': call.id, 'from': user.id,
            **guard_binds}).fetchone()
        if not claimed:
            db.session.rollback()
            release_agent(qs, target.id, sid)
            return jsonify({'error': 'The call changed hands before the transfer. Refresh and try again.'}), 409

        # A held caller: stop the music now that nothing can refuse the
        # transfer. Stopped before the reservation, a refusal would leave the
        # caller in silence while the agent's page still showed them on hold.
        # If it can't be stopped, nothing has moved and the agent stays on
        # hold.
        try:
            end_hold_for_handoff(call)
        except Exception as e:
            db.session.rollback()
            release_agent(qs, target.id, sid)
            logger.error(f"transfer {call_id}: could not end the hold: {e}")
            return jsonify({'error': "Couldn't stop the hold music, so the call wasn't transferred. Try again."}), 502

        # This agent's leg, membership and talk time stay open until the old
        # conference is over (call_transfer.offer_transfer_once): their line
        # might not hang up, and then the call comes back to them.
        # Marked before the commit that makes the call "assigned with nobody
        # on it", so nothing reads that state without knowing it's a transfer.
        mark_transfer(call, to_user=target, from_user=user, note=note)
        # Translation is the new agent's to need or not.
        from app.services.call_language import flag_translation_if_mismatched
        flag_translation_if_mismatched(call, target)
        db.session.commit()
        db.session.refresh(call)
    except Exception as e:
        db.session.rollback()
        release_agent(qs, target.id, sid)
        return safe_error("Couldn't transfer the call", e, 500)

    # No offer yet, and this agent stays busy: both change when the caller's
    # after-conference fetch shows the old conference is over
    # (call_transfer.offer_transfer_once). Until then their line may still
    # be open.
    watch_transfer(call)

    by = getattr(user, 'name', None) or user.email
    from app.services.callcenter_socketio import emit_call_update
    emit_call_update(call)
    emit_call_event(call.id, 'transfer', {
        'action': 'transfer', 'from': by, 'to': target_name, 'note': note or None,
    }, sid)
    logger.info(f"Call {call.id} transferred by {user.id} to {target.id}")
    return jsonify({
        'success': True,
        'call_id': call.id,
        'to': {'id': target.id, 'name': target_name},
        'frontend_action': 'sdk_hangup',
    })


TTS_MAX_CHARS = 500
TTS_PENDING_TTL_SECONDS = 600


def tts_pending_key(control_id):
    return f"play_tts:{control_id}"


@call_control_bp.route('/<call_id>/play', methods=['POST'])
@require_auth
@rate_limit('call-tts', 30, 60)
def play_into_call(call_id):
    """Speak typed text to the caller (the agent's TTS). Body: ``{text}``.

    Plays on the caller's own leg with ``direction: listen`` (the leg this
    app owns the record of), never on a leg id from the browser. It shows
    in the live transcript as the agent's side. ``calling.play`` answers
    200 whether or not it ran, so the play carries a signed ``status_url``
    and /api/webhooks/play-status reports ``finished`` or ``error`` to the
    event stream. ``control_id`` is required; without it nothing plays (see
    SignalWireAPI.play_tts).
    """
    import uuid
    from app.utils.url_utils import signed_webhook_url

    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check
    if not call.signalwire_call_sid:
        return jsonify({'error': 'This call has no live leg to play into.'}), 409

    data = request.get_json(silent=True) or {}
    text = data.get('text')
    text = text.strip() if isinstance(text, str) else ''
    if not text:
        return jsonify({'error': 'Type something to say.'}), 400
    if len(text) > TTS_MAX_CHARS:
        return jsonify({'error': f'Keep it under {TTS_MAX_CHARS} characters.'}), 400

    control_id = f"tts-{uuid.uuid4().hex[:16]}"
    agent = getattr(request.current_user, 'name', None) or request.current_user.email
    redis_client = get_redis_client()
    if redis_client is not None:
        try:
            redis_client.set(tts_pending_key(control_id), json.dumps({
                'call_id': call.id, 'call_sid': call.signalwire_call_sid, 'text': text, 'agent': agent,
            }), ex=TTS_PENDING_TTL_SECONDS)
        except Exception as e:
            logger.warning(f"play_tts: pending record failed for {control_id}: {e}")

    try:
        get_signalwire_api().play_tts(
            call.signalwire_call_sid, text,
            control_id=control_id,
            status_url=signed_webhook_url(f"{get_base_url()}/api/webhooks/play-status"),
        )
    except Exception as e:
        logger.error(f"Failed to play TTS into call {call_id}: {e}")
        return safe_error("Couldn't send that to the caller", e, 502)

    emit_call_event(call.id, 'play', {
        'action': 'play_tts', 'state': 'sent', 'text': text, 'agent': agent,
    }, call.signalwire_call_sid)
    # The transcript keeps what was typed; the transcriber only hears the
    # audio, with no sign it came from the keyboard.
    from app.services.transcript_notes import add_note
    add_note(call, 'say', text, request.current_user)
    return jsonify({'success': True, 'call_id': call.id, 'control_id': control_id}), 202


RECORDING_LOCK_TTL_SECONDS = 30


@contextmanager
def _recording_change(redis_client, call):
    """Start and Stop one at a time per call. A Stop landing between a
    Start's reservation and its command would stop nothing, clear the
    control_id and leave the new recording running with no way to stop it.
    Yields whether this request holds the call's lock (long enough for the
    consent notice and the command, each bounded by the REST timeout)."""
    from app.services.coach import _RELEASE_LOCK_LUA
    key = f'recording:lock:{call.id}'
    token = uuid.uuid4().hex
    held = bool(redis_client.set(key, token, nx=True, ex=RECORDING_LOCK_TTL_SECONDS))
    try:
        yield held
    finally:
        if held:
            try:
                redis_client.eval(_RELEASE_LOCK_LUA, 1, key, token)
            except Exception as e:
                logger.warning(f"recording lock release failed for call {call.id}: {e}")


_RECORDING_BUSY = "The recording is changing. Try again in a moment."


@call_control_bp.route('/<call_id>/record/start', methods=['POST'])
@require_auth
@require_permission('can_control_recording')
def start_recording(call_id):
    """Record the call (both sides, stereo) until /record/stop or the end
    of the call.

    ``calling.record`` needs a ``control_id`` (to stop it by) and answers
    200 whether or not it ran, so the control_id is chosen here and kept in
    Redis before the command goes out, and the recording reports to
    /api/webhooks/record-status: ``recording`` (it started), ``finished``
    (with the file's URL). SignalWireAPI.start_recording has the command's
    shape. Start and Stop on one call never overlap (``_recording_change``).
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Ownership gate: the permission alone would let any user with
    # can_control_recording start or stop recording on another visitor's
    # call by id.
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    if not call.signalwire_call_sid or call.ended_at is not None:
        return jsonify({'error': 'This call has no live leg to record.'}), 409
    redis_client = get_redis_client()
    if redis_client is None:
        return jsonify({'error': "Recording isn't available right now."}), 503
    with _recording_change(redis_client, call) as held:
        if not held:
            return jsonify({'error': _RECORDING_BUSY}), 409
        return _start_recording(call, redis_client)


def _start_recording(call, redis_client):
    from app.utils.url_utils import signed_webhook_url
    key = f'recording:{call.id}'
    control_id = f"rec-{uuid.uuid4().hex[:16]}"
    # One at a time: kept before the command goes out, so a second click
    # can't start a recording nothing could stop.
    if not redis_client.set(key, control_id, nx=True, ex=TRANSLATE_STATE_TTL_SECONDS):
        return jsonify({'success': True, 'call_id': call.id, 'recording': True,
                        'control_id': redis_client.get(key)}), 200

    try:
        sw_api = get_signalwire_api()
        # The same consent notice the whole-call recording plays at answer
        # (swml.py), when the admin has it on: the caller hears they are
        # being recorded. Best-effort; it never blocks the recording.
        from app.models.system_config import SystemConfig
        if SystemConfig.get('recording.consent_enabled', 'true',
                            workspace_id=call.workspace_id).strip().lower() == 'true':
            try:
                # The language this call is in, else the contact's.
                from app.services.consent_notice import consent_notice, notice_language
                language = notice_language(
                    call.caller_language,
                    getattr(call.contact, 'preferred_language', None),
                )
                notice = consent_notice(language, workspace_id=call.workspace_id)
                sw_api.play_tts(
                    call.signalwire_call_sid,
                    notice['text'],
                    control_id=f"consent-{uuid.uuid4().hex[:16]}",
                    voice=notice['voice'],
                )
            except Exception as e:
                logger.warning(f"start_recording {call.id}: consent notice failed: {e}")
        result = sw_api.start_recording(
            call.signalwire_call_sid, control_id=control_id,
            status_url=signed_webhook_url(f"{get_base_url()}/api/webhooks/record-status"),
        )

        emit_call_event(call.id, 'record', {
            'action': 'start',
            'agent': request.current_user.email,
            'control_id': control_id
        }, call.signalwire_call_sid)

        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

        return jsonify({
            'success': True,
            'call_id': call.id,
            'recording': True,
            'control_id': control_id,
            'result': result
        }), 200
    except Exception as e:
        # As with hold music, a lost reply doesn't mean it isn't recording:
        # ask it to stop before letting go of the control_id. If even that
        # fails, it may be recording: keep the control_id so Stop can end it.
        logger.error(f"Failed to start recording for call {call.id}: {str(e)}")
        try:
            get_signalwire_api().stop_recording(call.signalwire_call_sid, control_id)
        except Exception as stop_error:
            logger.error(f"start_recording {call.id}: stop after failure also failed: {stop_error}")
            return jsonify({
                'error': "Couldn't confirm the recording started. Stop it to be sure it isn't running.",
                'recording': True,
            }), 502
        redis_client.delete(key)
        return safe_error("Couldn't start the recording", e, 502)


@call_control_bp.route('/<call_id>/record/status', methods=['GET'])
@require_auth
def recording_status(call_id):
    """Return whether this call currently has an active manual recording.

    Reports the presence of the `recording:{call_id}` Redis key set by
    start_recording. Does not know about the default SWML-level recording;
    the UI treats absence of a key as "not under manual control".
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    redis_client = get_redis_client()
    control_id = redis_client.get(f'recording:{call.id}') if redis_client else None
    return jsonify({
        'active': bool(control_id),
        'control_id': control_id,
        'recording_url': call.recording_url,
    }), 200


@call_control_bp.route('/<call_id>/record/stop', methods=['POST'])
@require_auth
@require_permission('can_control_recording')
def stop_recording(call_id):
    """Stop the recording /record/start began (never while a Start is
    still going out: ``_recording_change``)."""
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Ownership gate (see start_recording).
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    redis_client = get_redis_client()
    if redis_client is None:
        return jsonify({'error': "Recording isn't available right now."}), 503
    with _recording_change(redis_client, call) as held:
        if not held:
            return jsonify({'error': _RECORDING_BUSY}), 409
        return _stop_recording(call, redis_client)


def _stop_recording(call, redis_client):
    from app.services.coach import _RELEASE_LOCK_LUA
    try:
        key = f'recording:{call.id}'
        control_id = redis_client.get(key)
        if not control_id:
            # Nothing of ours to stop (it already finished, or never started).
            return jsonify({'success': True, 'call_id': call.id, 'recording': False}), 200

        sw_api = get_signalwire_api()
        result = sw_api.stop_recording(call.signalwire_call_sid, control_id)

        # Only this recording's state (compare-and-delete).
        redis_client.eval(_RELEASE_LOCK_LUA, 1, key, control_id)
        # Every open view of the call, not just this one: the record-status
        # webhook that follows no longer names the current recording, so it
        # stays quiet (webhooks.record_status).
        socketio.emit('recording_status', {
            'call_sid': call.signalwire_call_sid, 'status': 'stopped',
        }, room=call.signalwire_call_sid)

        emit_call_event(call.id, 'record', {
            'action': 'stop',
            'agent': request.current_user.email
        }, call.signalwire_call_sid)

        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

        return jsonify({'success': True, 'call_id': call.id, 'recording': False, 'result': result}), 200
    except Exception as e:
        logger.error(f"Failed to stop recording for call {call.id}: {str(e)}")
        return safe_error("Couldn't stop the recording", e, 502)


# ==================== Live Translate Endpoints ====================

def _stop_agent_leg_translation(sw_api, redis_client, call):
    """Stop the agents' halves of a call's translation (each runs on that
    agent's own line) and forget them. A line that has already hung up took
    its session with it."""
    key = f'translate_legs:{call.id}'
    try:
        legs = redis_client.smembers(key) if redis_client else set()
    except Exception:
        legs = set()
    for leg in legs:
        leg = leg.decode() if isinstance(leg, bytes) else leg
        try:
            sw_api.stop_live_translate(leg)
        except Exception as e:
            logger.info(f"call {call.id}: agent line {leg} had no translation to stop: {e}")
    try:
        if redis_client:
            redis_client.delete(key)
    except Exception:
        pass


def _resume_transcription(sw_api, call):
    """Transcribe the caller's leg again after its translation stopped."""
    try:
        from app.services.call_language import derive_call_language
        from app.utils.url_utils import signed_webhook_url, get_base_url
        sw_api.resume_transcription(
            call.signalwire_call_sid,
            signed_webhook_url(f"{get_base_url()}/api/webhooks/transcription"),
            derive_call_language(call),
        )
    except Exception as e:
        logger.warning(f"call {call.id}: transcription not resumed after translation: {e}")


@call_control_bp.route('/<call_id>/translate/start', methods=['POST'])
@require_auth
def start_translate(call_id):
    """Start (or change) bidirectional live_translate on a call's customer leg.

    Body: { "from_lang": "es-ES", "to_lang": "en-US" }
    If translation is already active, this changes the language pair by
    stopping the session and starting a new one.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Ownership gate: live_translate plays audio into the customer leg.
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    data = request.get_json() or {}
    from_lang = (data.get('from_lang') or call.caller_language or 'en-US').strip()
    to_lang = (data.get('to_lang') or 'en-US').strip()

    if from_lang == to_lang:
        return jsonify({'error': 'from_lang and to_lang must differ'}), 400

    redis_client = get_redis_client()
    # One start at a time per call: the agent's click and Assist's (the same
    # endpoint, with only_if_inactive) must not both read "not on" and both
    # start a pair.
    start_lock = f'translate:starting:{call.id}'
    if redis_client is not None and not redis_client.set(start_lock, '1', nx=True, ex=20):
        return jsonify({'error': 'Translation is already starting.', 'active': True}), 409
    try:
        return _start_translate(call, call_id, data, from_lang, to_lang, redis_client)
    finally:
        if redis_client is not None:
            try:
                redis_client.delete(start_lock)
            except Exception:
                pass


def _start_translate(call, call_id, data, from_lang, to_lang, redis_client):
    already_active = redis_client.get(f'translate:{call.id}') if redis_client else None
    # Assist starting it for the agent must never replace a pair the agent
    # chose: a change of languages is the manual control's to make.
    if already_active and data.get('only_if_inactive') is True:
        return jsonify({'error': 'Translation is already on.', 'active': True}), 409

    try:
        sw_api = get_signalwire_api()
        if already_active:
            # live_translate has no `update` action in the SWML docs, only
            # start, stop, summarize and inject. To change languages mid-call,
            # stop the session and start a fresh one with the new pair. The
            # brief audio gap is acceptable.
            try:
                sw_api.stop_live_translate(call.signalwire_call_sid)
                # The agents' halves too: left on record, they would be
                # skipped on the restart and keep translating into the old
                # language.
                _stop_agent_leg_translation(sw_api, redis_client, call)
                # Forget the old pair now, not when the new one starts, or a
                # failed start would leave it on record as running while
                # nothing translates.
                if redis_client:
                    redis_client.delete(f'translate:{call.id}')
                emit_call_event(call.id, 'translate', {'action': 'stopped', 'reason': 'restart'},
                                call.signalwire_call_sid)
            except Exception as stop_err:
                # If stop fails because no session exists server-side (Redis
                # out of sync), log and proceed: start errors clearly if the
                # session is really alive.
                logger.warning(
                    f"stop_live_translate before restart failed on call {call.id}: {stop_err}"
                )
            action = 'updated'
        else:
            action = 'started'

        from app.utils.url_utils import signed_webhook_url, get_base_url
        from app.services.call_language import derive_call_language
        result = sw_api.translate_in_place_of_transcription(
            call.signalwire_call_sid, from_lang, to_lang,
            signed_webhook_url(f"{get_base_url()}/api/webhooks/transcription"),
            restore_lang=derive_call_language(call),
        )

        # The agent's half runs on the agent's own line.
        from app.api.conferences import _translate_agents_in_conference
        call.caller_language = from_lang
        call.needs_translation = True
        _translate_agents_in_conference(call, speaks=to_lang)

        # Mark translation as on, so the UI and later toggles know the state.
        if redis_client:
            redis_client.setex(f'translate:{call.id}',
                               TRANSLATE_STATE_TTL_SECONDS,
                               json.dumps({'from_lang': from_lang, 'to_lang': to_lang}))

        # Persist on the Call so other agents (takeovers, supervisors) see it.
        call.caller_language = from_lang
        call.needs_translation = True
        db.session.commit()

        emit_call_event(call.id, 'translate', {
            'action': action,
            'from_lang': from_lang,
            'to_lang': to_lang,
            'agent': request.current_user.email,
        }, call.signalwire_call_sid)

        return jsonify({
            'success': True,
            'call_id': call.id,
            'action': action,
            'from_lang': from_lang,
            'to_lang': to_lang,
            'result': result,
        }), 200
    except Exception as e:
        logger.error(f"Failed to start translate for call {call_id}: {str(e)}")
        return safe_error('Failed to start live translation', e, 500)


@call_control_bp.route('/<call_id>/translate/stop', methods=['POST'])
@require_auth
def stop_translate(call_id):
    """Stop live_translate on a call's customer leg."""
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Ownership gate (see start_translate).
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    try:
        sw_api = get_signalwire_api()
        result = sw_api.stop_live_translate(call.signalwire_call_sid)
        # The translation was the leg's transcriber: without this the
        # transcript stops with it.
        _resume_transcription(sw_api, call)

        redis_client = get_redis_client()
        _stop_agent_leg_translation(sw_api, redis_client, call)
        if redis_client:
            redis_client.delete(f'translate:{call.id}')

        call.needs_translation = False
        db.session.commit()

        emit_call_event(call.id, 'translate', {
            'action': 'stopped',
            'agent': request.current_user.email,
        }, call.signalwire_call_sid)

        return jsonify({'success': True, 'call_id': call.id, 'result': result}), 200
    except Exception as e:
        logger.error(f"Failed to stop translate for call {call_id}: {str(e)}")
        return safe_error('Failed to stop live translation', e, 500)


@call_control_bp.route('/<call_id>/translate/status', methods=['GET'])
@require_auth
def translate_status(call_id):
    """Get current translation state for a call."""
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    redis_client = get_redis_client()
    raw = redis_client.get(f'translate:{call.id}') if redis_client else None
    state = json.loads(raw) if raw else None

    return jsonify({
        'active': state is not None,
        'from_lang': state.get('from_lang') if state else None,
        'to_lang': state.get('to_lang') if state else None,
        'caller_language': call.caller_language,
        'needs_translation': call.needs_translation,
    }), 200


# No DTMF endpoint: SignalWire's REST call commands have no way to send
# keypad digits into a call. calling.send_digits is not one of them; it is
# answered 200 and ignored.


# ==================== Monitoring Endpoints ====================

def _listen_permission(call):
    """``(is_human_call, flag)``: listening to a call a person is handling
    (in its conference) takes `can_listen_human_calls`; anything else
    (the AI, or waiting) takes `can_listen_ai_calls`. Checked at Listen and
    again at every renewal, since a call can move from the AI to a person."""
    is_human_call = bool(call.conference_name and call.handler_type == 'human')
    return is_human_call, ('can_listen_human_calls' if is_human_call else 'can_listen_ai_calls')


def _tap_uri(call):
    """Where a call's tap streams to: the tap relay, under the call's
    SignalWire sid. The relay emits to ``tap:<id from the URL>``, and the
    join_tap handler keys the room off ``signalwire_call_sid`` (the only
    identifier the frontend has at room-join time), so the URL must carry
    the sid, not ``call.id``, or no supervisor receives audio."""
    ws_url = get_base_url().replace('http://', 'ws://').replace('https://', 'wss://')
    return signed_tap_stream_url(ws_url, call.signalwire_call_sid)


@call_control_bp.route('/<call_id>/monitor/start', methods=['POST'])
@require_auth
def start_monitor(call_id):
    """Start listening to an active call, through a SignalWire tap of the
    caller's leg streamed to the page (call_listen). The tap carries both
    what the caller says and what they hear: the AI, or once a person has
    the call, its conference (the agent, and anyone barged in). It keeps
    streaming as the caller moves from the AI or hold into the conference.
    Human-handled calls use the tap too, not a silent conference join.

    Permission: `can_listen_ai_calls` or `can_listen_human_calls` depending on
    who is handling the call, checked before any SignalWire RPC. Agents must
    not be able to silently observe arbitrary calls they're not on.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    user = request.current_user

    is_human_call, required_flag = _listen_permission(call)
    if not user.has_permission(required_flag):
        return jsonify({
            'error': 'Missing required permissions',
            'required_permissions': [required_flag],
            'missing_permissions': [required_flag],
            'call_type': 'human' if is_human_call else 'ai',
        }), 403

    # The call lookup runs under the tenancy auto-filter, so another
    # workspace's call has already 404'd by this point.

    redis_client = get_redis_client()

    try:
        # One tap per call, shared by everyone listening (call_listen);
        # ``session`` names the listening panel, which renews itself while
        # it plays (monitor/renew).
        from app.services import call_listen
        session = (request.get_json(silent=True) or {}).get('session')
        try:
            control_id, started, joined = call_listen.start(
                call, user.id, session, _tap_uri(call), get_signalwire_api(), redis_client)
        except call_listen.ListenBusy:
            return jsonify({'error': 'Listen is starting or stopping on this call. Try again.'}), 503

        if joined:
            emit_call_event(call.id, 'monitor', {
                'action': 'start',
                'monitor_type': 'tap',
                'agent': user.email,
                'control_id': control_id,
                'shared': not started,
            }, call.signalwire_call_sid)

        return jsonify({
            'success': True,
            'monitor_type': 'tap',
            'control_id': control_id,
        }), 200

    except Exception as e:
        logger.error(f"Failed to start monitoring call {call_id}: {str(e)}")
        return safe_error('Failed to start monitoring the call', e, 500)


@call_control_bp.route('/<call_id>/monitor/stop', methods=['POST'])
@require_auth
def stop_monitor(call_id):
    """Stop monitoring an active call.

    Permission-wise this is the tear-down half of start_monitor. It is
    allowed with either listen permission: a user who got in must be able
    to get out even if their role was narrowed mid-session.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    user = request.current_user
    if not (user.has_permission('can_listen_ai_calls')
            or user.has_permission('can_listen_human_calls')):
        return jsonify({
            'error': 'Missing required permissions',
            'required_permissions': ['can_listen_ai_calls', 'can_listen_human_calls'],
        }), 403

    redis_client = get_redis_client()

    try:
        # Listening to its tap: leave it (the last listener out stops it).
        # From one panel (``session``), or all of the user's without one.
        from app.services import call_listen
        session = (request.get_json(silent=True) or {}).get('session')
        if call_listen.listening(call, user.id, redis_client, session=session):
            try:
                stopped = call_listen.stop(call, user.id, get_signalwire_api(), redis_client, session=session)
            except call_listen.ListenBusy:
                return jsonify({'error': 'Listen is starting or stopping on this call. Try again.'}), 503

            emit_call_event(call.id, 'monitor', {
                'action': 'stop',
                'monitor_type': 'tap',
                'agent': user.email,
                'tap_stopped': stopped,
            }, call.signalwire_call_sid)

            return jsonify({'success': True, 'monitor_type': 'tap'}), 200

        # Not listening: nothing to stop, and nothing to tell the call's
        # page (the desktop sends this on every answer, listening or not).
        return jsonify({'success': True, 'monitor_type': 'tap', 'listening': False}), 200

    except Exception as e:
        logger.error(f"Failed to stop monitoring call {call_id}: {str(e)}")
        return safe_error('Failed to stop monitoring the call', e, 500)


@call_control_bp.route('/<call_id>/monitor/renew', methods=['POST'])
@require_auth
def renew_monitor(call_id):
    """A listening panel says it still is (call_listen.renew), every so
    often while it plays. Never starts listening: a renewal answered after
    the panel's Stop leaves it stopped. For a panel still listening, a tap
    that has gone quiet is started again, so the call-specific permission
    Listen needs is checked again too. ``listening: false`` tells the panel
    it was dropped (silent too long, or no longer allowed), so it can show
    that."""
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    user = request.current_user
    if not (user.has_permission('can_listen_ai_calls')
            or user.has_permission('can_listen_human_calls')):
        return jsonify({
            'error': 'Missing required permissions',
            'required_permissions': ['can_listen_ai_calls', 'can_listen_human_calls'],
        }), 403

    session = (request.get_json(silent=True) or {}).get('session')
    if not session:
        return jsonify({'error': 'session is required'}), 400

    from app.services import call_listen
    # Allowed to listen to this call as it is now? It may have moved from
    # the AI to a person since Listen, or the permission gone: then this
    # panel stops (and the tap, if it was the last listener).
    _, required_flag = _listen_permission(call)
    if not user.has_permission(required_flag):
        try:
            call_listen.stop(call, user.id, get_signalwire_api(), get_redis_client(), session=session)
        except call_listen.ListenBusy:
            return jsonify({'error': 'Listen is starting or stopping on this call. Try again.'}), 503
        except Exception as e:
            logger.warning(f"renew_monitor: could not stop the listening of {user.id} to {call_id}: {e}")
        return jsonify({'listening': False, 'reason': 'not_permitted'}), 200
    try:
        listening = call_listen.renew(call, user.id, session, _tap_uri(call), get_signalwire_api(),
                                      get_redis_client())
    except call_listen.ListenBusy:
        return jsonify({'error': 'Listen is starting or stopping on this call. Try again.'}), 503
    except Exception as e:
        logger.error(f"Failed to renew listening to call {call_id}: {e}")
        return safe_error('Failed to renew listening', e, 502)
    return jsonify({'listening': listening}), 200


# ==================== Multi-Agent Conferencing Endpoints ====================

@call_control_bp.route('/<call_id>/request-backup', methods=['POST'])
@require_auth
def request_backup(call_id):
    """Request a backup agent to join the current call's conference.

    Finds an available agent from the queue (excluding the requesting agent),
    and sends them a call assignment notification.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Ownership gate: request_backup pulls another agent into this call's
    # conference and fires a call assignment. Without it, anyone could drag
    # agents into any conference and spam assignments.
    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check:
        return owner_check

    if not call.conference_name:
        return jsonify({'error': 'Call must be in a conference to request backup'}), 400

    data = request.get_json() or {}
    queue_slug = data.get('queue_id') or call.queue_id or 'support'

    try:
        redis_client = get_redis_client()
        from app.services.queue_service import QueueService
        queue_service = QueueService(redis_client, workspace_id=call.workspace_id)

        # Available agents other than the requesting one.
        available = queue_service.get_available_agents(queue_slug)
        available = [a for a in available if str(a) != str(request.current_user.id)]

        if not available:
            # Says what would make it work: alone on the floor (a new install,
            # a first look at the product), "no agents" read as a fault.
            return jsonify({'error': (
                'Nobody else is available on this queue right now. Backup needs '
                'a second agent who is signed in, Available, and has this queue '
                'switched on under My queues. No second agent yet? Add one '
                'under Settings, User Management.'), 'code': 'no_backup_agent'}), 404

        # The queue for the routing strategy: the call's workspace's, since a
        # platform user's request sees every workspace's queues.
        from app.models.queue import Queue
        from app.tenancy import DEFAULT_WORKSPACE_ID
        queue = Queue.query.filter_by(
            slug=queue_slug, workspace_id=call.workspace_id or DEFAULT_WORKSPACE_ID,
        ).first()
        strategy = queue.routing_strategy if queue else 'round_robin'
        skill_levels = {}
        if queue:
            from app.models.queue import QueueAgentAssignment
            assignments = QueueAgentAssignment.query.filter_by(queue_id=queue.id).all()
            skill_levels = {str(a.user_id): a.skill_level for a in assignments}

        # Match the backup agent to the caller's language when known.
        agent_languages = queue_service.get_languages_for_agents(available)

        selected_agent_id = queue_service.select_agent(
            queue_slug, strategy, available, skill_levels,
            caller_language=call.caller_language,
            agent_languages=agent_languages,
        )

        if not selected_agent_id:
            return jsonify({'error': 'No suitable agent found'}), 404

        from app.services.call_transfer import workspace_users
        selected_user = workspace_users(call).filter(User.id == int(selected_agent_id)).first()
        if not selected_user:
            return jsonify({'error': 'Selected agent not found'}), 404

        max_leg = db.session.query(db.func.max(CallLeg.leg_number)).filter_by(call_id=call.id).scalar() or 0
        backup_leg = CallLeg(
            call_id=call.id,
            leg_type='backup',
            leg_number=max_leg + 1,
            user_id=selected_user.id,
            status='connecting',
            conference_name=call.conference_name,
        )
        db.session.add(backup_leg)
        db.session.commit()

        assignment_data = {
            'type': 'backup',
            'call': call.to_dict(include_contact=True),
            'requesting_agent': {
                'id': request.current_user.id,
                'name': request.current_user.name or request.current_user.email,
                'email': request.current_user.email,
            },
            'conference_name': call.conference_name,
            'leg_id': backup_leg.id,
            'call_db_id': call.id,
        }
        socketio.emit('call_assignment', assignment_data, room=str(selected_agent_id))
        from app.services.call_offers import start_timer
        start_timer(call, selected_agent_id, kind='join')

        emit_call_event(call.id, 'conference', {
            'action': 'backup_requested',
            'requesting_agent': request.current_user.email,
            'selected_agent': selected_user.email,
        }, call.signalwire_call_sid)

        return jsonify({
            'success': True,
            'selected_agent_id': selected_user.id,
            'selected_agent_name': selected_user.name or selected_user.email,
            'leg_id': backup_leg.id,
        }), 200

    except Exception as e:
        logger.error(f"Failed to request backup for call {call_id}: {str(e)}")
        return safe_error('Failed to request backup', e, 500)


def _pick_supervisor(qs, candidates):
    """Who an escalation rings: an Available supervisor first (queue
    routing's own check: a browser open, no ring pending), else one who
    doesn't take queue calls but could answer now; None when nobody can.
    It never falls back to an offline supervisor: that ring would reach
    nobody and the agent would wait out the full ring."""
    available_ids = qs.get_available_agents()
    available = [s for s in candidates if str(s.id) in available_ids]
    if available:
        return available[0]
    reachable = [s for s in candidates if _reachable_supervisor(qs, s)]
    return reachable[0] if reachable else None


def _reachable_supervisor(qs, user) -> bool:
    """A supervisor outside queue routing who could answer an escalation
    now: a browser open, and not on Break, on a call or already being rung."""
    from app.services.agent_presence import call_holding
    from app.services.agent_sockets import has_browser
    from app.services.call_offers import ringing
    if ringing(user.id) or not has_browser(user.id):
        return False
    state = qs.get_agent_status(str(user.id)) or {}
    if state.get('status') in ('break', 'busy'):
        return False
    return call_holding(user.id, state) is None


@call_control_bp.route('/<call_id>/escalate', methods=['POST'])
@require_auth
def escalate_to_supervisor(call_id):
    """Escalate an active call to a supervisor.

    Finds an available supervisor/admin and sends them a call assignment notification.
    Supports whisper mode where the supervisor can only speak to the agent (not the customer).
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    # Cross-workspace call ids don't resolve under the tenancy auto-filter,
    # so another tenant's call can't be escalated.

    if not call.conference_name:
        return jsonify({'error': 'Call must be in a conference to escalate'}), 400

    data = request.get_json() or {}
    whisper_mode = data.get('whisper', False)

    # Whisper mode: the supervisor speaks one-way to the requesting agent.
    # The coaching is the supervisor's to do, so it's their can_whisper that
    # counts and only supervisors who may coach are rung. Asking to be
    # coached needs no permission (agents don't have can_whisper).
    # A non-whisper escalation is a full-participant supervisor join.
    try:
        # Supervisors and admins, not all of SUPERVISORY_ROLES: this looks
        # for someone other than the requester (User.id != current_user.id
        # below), and a hosted workspace's only 'visitor' is always the
        # requester, so adding the role would change nothing. The call's
        # workspace's people, with platform users counted in the default
        # workspace (see workspace_users).
        from app.services.call_transfer import workspace_users
        candidates = workspace_users(call).filter(
            User.role.in_(['supervisor', 'admin']),
            User.is_active == True,
            User.id != request.current_user.id
        ).all()
        if whisper_mode:
            candidates = [c for c in candidates if c.has_permission('can_whisper')]

        if not candidates:
            return jsonify({'error': 'No supervisors found in the system'}), 404

        redis_client = get_redis_client()
        from app.services.queue_service import QueueService
        supervisor = _pick_supervisor(QueueService(redis_client), candidates)
        if supervisor is None:
            return jsonify({'error': 'No supervisor is available right now.'}), 404

        max_leg = db.session.query(db.func.max(CallLeg.leg_number)).filter_by(call_id=call.id).scalar() or 0
        esc_leg = CallLeg(
            call_id=call.id,
            leg_type='supervisor',
            leg_number=max_leg + 1,
            user_id=supervisor.id,
            status='connecting',
            conference_name=call.conference_name,
        )
        db.session.add(esc_leg)
        db.session.commit()

        # The requesting agent's leg SID, for coach mode.
        agent_call_sid = None
        if whisper_mode:
            agent_legs = CallLeg.query.filter_by(
                call_id=call.id,
                user_id=request.current_user.id,
                status='active'
            ).first()
            if agent_legs and agent_legs.signalwire_sid:
                agent_call_sid = agent_legs.signalwire_sid
            if not agent_call_sid:
                # Nothing to coach: the supervisor's join would be refused
                # (conferences.py fails a whisper closed rather than join them
                # as a full participant). Say so now instead of ringing them.
                esc_leg.end_leg(reason='whisper_unavailable')
                db.session.commit()
                return jsonify({
                    'error': "Whisper isn't available on this call yet. Escalate without whisper, or try again.",
                    'code': 'whisper_unavailable',
                }), 409

        # prepare-join lets the supervisor in as this ring says, not as their
        # page asks; a ring nobody could answer isn't worth ringing.
        from app.services.call_offers import note_join_shape
        if not note_join_shape(esc_leg.id, whisper_mode=whisper_mode, agent_call_sid=agent_call_sid):
            esc_leg.end_leg(reason='ring_failed')
            db.session.commit()
            return jsonify({'error': "Couldn't ring a supervisor right now. Try again."}), 503

        assignment_data = {
            'type': 'escalation',
            'call': call.to_dict(include_contact=True),
            'requesting_agent': {
                'id': request.current_user.id,
                'name': request.current_user.name or request.current_user.email,
                'email': request.current_user.email,
            },
            'conference_name': call.conference_name,
            'leg_id': esc_leg.id,
            'call_db_id': call.id,
            'whisper_mode': whisper_mode,
            'agent_call_sid': agent_call_sid,
        }
        socketio.emit('call_assignment', assignment_data, room=str(supervisor.id))
        from app.services.call_offers import start_timer
        start_timer(call, supervisor.id, kind='join')

        emit_call_event(call.id, 'conference', {
            'action': 'escalation_requested',
            'requesting_agent': request.current_user.email,
            'supervisor': supervisor.email,
            'whisper_mode': whisper_mode,
        }, call.signalwire_call_sid)

        return jsonify({
            'success': True,
            'supervisor_id': supervisor.id,
            'supervisor_name': supervisor.name or supervisor.email,
            'leg_id': esc_leg.id,
            'whisper_mode': whisper_mode,
        }), 200

    except Exception as e:
        logger.error(f"Failed to escalate call {call_id}: {str(e)}")
        return safe_error('Failed to escalate call', e, 500)


# ==================== Observer actions (whisper / barge) ====================
#
# Supervisor-initiated joins to a call the supervisor is not on: the other
# half of the observer surface next to monitor/start (Listen). Unlike
# escalate (agent asks, supervisor gets an assignment), the observer acts
# directly. This mints the same Redis conference_join token
# prepare_conference_join uses, and the observer's browser dials the
# returned resource address via Call Fabric. The agent-conference SWML
# webhook (conferences.py) shapes the join from token['type']:
#   whisper: join_conference with coach=<agent leg SID>; the supervisor
#            hears the room but is heard only by the agent.
#   barge:   full-participant join, silent entry (no beep).
# Conference-based (human-handled) calls only; AI calls have takeover.

def _mint_observer_join(call, user, mode, agent_call_sid=None):
    """Store observer-join params in Redis and return the dial payload."""
    import uuid
    token = str(uuid.uuid4())
    token_data = {
        'agent_id': str(user.id),
        'conf': call.conference_name,
        'call_id': str(call.id),
        'type': mode,
    }
    if agent_call_sid:
        token_data['agent_call_sid'] = agent_call_sid
    redis_client = get_redis_client()
    redis_client.setex(f'conference_join:{token}', 300, json.dumps(token_data))

    resource_address = os.getenv('AGENT_CONFERENCE_RESOURCE', '/public/agent-conference-swml')
    return {
        'success': True,
        'mode': mode,
        'token': token,
        'dial_address': f"{resource_address}?token={token}",
        'conference_name': call.conference_name,
    }


@call_control_bp.route('/<call_id>/observe/whisper', methods=['POST'])
@require_auth
@require_permission('can_whisper')
def observe_whisper(call_id):
    """Supervisor-initiated whisper: coach the agent on a call you're not on.

    Joins the call's conference with SignalWire's ``coach`` member shape:
    the supervisor hears everything, but their audio reaches only the
    agent's leg. Returns a ``dial_address`` the supervisor's browser dials
    via Call Fabric; hanging that call up ends the whisper.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    if not call.conference_name:
        return jsonify({'error': 'Whisper requires a conference-based call'}), 400

    # Coach targeting needs the agent's live leg SID. Prefer the leg of the
    # agent handling the call (an earlier agent's leg left open would coach
    # a dead line), then the earliest live agent leg; a backup agent's leg
    # will do.
    live_legs = (
        CallLeg.query.filter_by(call_id=call.id, status='active')
        .filter(CallLeg.leg_type.in_(['human_agent', 'backup']))
        .filter(CallLeg.signalwire_sid.isnot(None))
    )
    handler_id = call.resolve_handler_id()
    target_leg = (
        (live_legs.filter(CallLeg.user_id == handler_id).order_by(CallLeg.leg_number.desc()).first()
         if handler_id else None)
        or live_legs.order_by(CallLeg.leg_number.asc()).first()
    )
    if not target_leg:
        return jsonify({
            'error': 'No active human agent leg to whisper to',
        }), 409

    try:
        payload = _mint_observer_join(
            call, request.current_user, 'whisper', target_leg.signalwire_sid)
        emit_call_event(call.id, 'conference', {
            'action': 'whisper_started',
            'supervisor': request.current_user.email,
        }, call.signalwire_call_sid)
        return jsonify(payload), 200
    except Exception as e:
        logger.error(f"Failed to prepare whisper for call {call_id}: {str(e)}")
        return safe_error('Failed to prepare whisper', e, 500)


@call_control_bp.route('/<call_id>/observe/barge', methods=['POST'])
@require_auth
@require_permission('can_barge')
def observe_barge(call_id):
    """Supervisor-initiated barge: join a call you're not on with full audio.

    Full-participant conference join with silent entry (no beep). Returns a
    ``dial_address`` the supervisor's browser dials via Call Fabric; hanging
    that call up leaves the conference.
    """
    call = find_call(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    if not call.conference_name:
        return jsonify({'error': 'Barge requires a conference-based call'}), 400

    try:
        payload = _mint_observer_join(call, request.current_user, 'barge')
        emit_call_event(call.id, 'conference', {
            'action': 'barge_started',
            'supervisor': request.current_user.email,
        }, call.signalwire_call_sid)
        return jsonify(payload), 200
    except Exception as e:
        logger.error(f"Failed to prepare barge for call {call_id}: {str(e)}")
        return safe_error('Failed to prepare barge', e, 500)
