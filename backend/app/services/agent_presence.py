"""Who may change an agent's status, and where a call's end leaves them.

An agent's status (Redis ``agent:{id}``, app/services/queue_service) has two
kinds of writer: the agent's browser tabs, which say what the agent wants
(Available, Break, Offline) and mark the moments of their own call (busy when
it connects, wrap-up when it ends); and the call lifecycle, which reserves an
agent for a call (busy, with the call's id: dispatch, transfers) and frees
them when it's over.

While the call a reservation names is live, the reservation wins. If a
browser could overwrite it:
- the busy a page reports when its call connects would drop the call's id,
  so when the call ended nothing would know whom to free, and an agent whose
  page had reloaded would stay busy for the rest of their shift;
- a second tab restoring Available mid-offer would put the agent back in the
  pool and get them offered a second call;
- a reloaded page, idle while the server says busy, would go straight to
  wrap-up and back to Available, mid-call.
"""
import json
import logging
import time

logger = logging.getLogger(__name__)

# The agent is talking on a call in one of these (their line joined it):
# their status follows from the call even if Redis lost the reservation (a
# restart, a flush), and its end leaves them in wrap-up.
TALKING_STATUSES = ('active', 'answered', 'on_hold')
# A call in one of these holds the agent it's assigned to: offered, being
# answered, or talking.
LIVE_CALL_STATUSES = ('assigned',) + TALKING_STATUSES
# The page counts wrap-up down from 60 s (CallFabricContext ACW_SECONDS) and
# then sets the agent Available; this frees one whose page didn't (closed
# meanwhile, reloaded, or never saw the call end).
WRAP_UP_BACKSTOP_SECONDS = 90
# An agent's last tab disconnected: a reload or a network blip reconnects
# within seconds, so they're only taken out of routing after this.
DISCONNECT_GRACE_SECONDS = 20
# Statuses that say the agent is at their desk, so need a browser open.
AT_DESK_STATUSES = ('available', 'busy', 'after-call')

STATUSES = ('available', 'busy', 'after-call', 'break', 'offline')


def _queue_service():
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    redis_client = get_redis_client()
    return QueueService(redis_client) if redis_client else None


def call_holding(agent_id, state=None):
    """The live call this agent is reserved for or talking on, or None.

    ``state`` is their Redis status: its reservation counts while the call it
    names is still live and still theirs. Without one, a call the DB has them
    talking on still counts."""
    from app.models import Call
    try:
        uid = int(agent_id)
    except (TypeError, ValueError):
        return None
    calls = Call.query.execution_options(workspace_bypass=True)
    state = state or {}
    sid = state.get('current_call_id') if state.get('status') in ('busy', 'after-call') else None
    if sid:
        call = calls.filter(Call.signalwire_call_sid == sid).first()
        if (call is not None and call.assigned_agent_id == uid and call.ended_at is None
                and call.status in LIVE_CALL_STATUSES):
            return call
    return (calls.filter(Call.assigned_agent_id == uid,
                         Call.status.in_(TALKING_STATUSES),
                         Call.ended_at.is_(None))
            .first())


def _status_in(qs, agent_id, state):
    status = (state or {}).get('status')
    if status is None and qs.redis.sismember('agents:available', agent_id):
        # The status key expires (8 h); the pool's membership doesn't.
        status = 'available'
    return status


def current_status(agent_id):
    """The status ``agent_id`` has now, as routing sees it ('offline' when
    there's none). Raises when Redis is unavailable."""
    qs = _queue_service()
    if qs is None:
        raise RuntimeError('Redis not available')
    return status_through(qs, agent_id)


def status_through(qs, agent_id, state=None):
    """``current_status`` read through a QueueService the caller already
    has (``state``: the agent's record, if already read). The raw record
    alone says 'offline' for an agent Available for 8 hours, whose record
    expired while the pool kept them."""
    aid = str(agent_id)
    if state is None:
        state = qs.get_agent_status(aid)
    return _status_in(qs, aid, state) or 'offline'


def request_status(agent_id, status, for_leg=False):
    """The agent's browser asks for ``status``. Returns ``(status, reason)``:
    the status they have now, and why it isn't the one asked for (None when
    it is). Raises when Redis is unavailable.

    ``for_leg``: a Busy the page asks for only because one of its tabs joined
    a call it isn't assigned (a backup ring, Whisper, Barge). That leg goes
    with the tab, so if no browser took them Offline meanwhile, they come
    back Available (browser_back), not Busy with nothing to free them.

    On a live call they stay on it: Available would put them back in the
    pool mid-call, and a busy report keeps the call's id. Wrap-up is what the
    tab whose call just ended asks for (its line is gone; the call's end
    reaches us seconds later): it isn't routable, and keeps the call's id so
    that end still finds them. Break or Offline while a call is only being
    offered turns the offer down first (back to its queue for someone else);
    while talking, they end or hand on the call first (the page says so)."""
    qs = _queue_service()
    if qs is None:
        raise RuntimeError('Redis not available')
    aid = str(agent_id)
    state = qs.get_agent_status(aid)
    call = call_holding(aid, state)
    if call is not None and status in ('break', 'offline') and call.status == 'assigned':
        from app.services.queue_dispatch import requeue_declined_offer
        if requeue_declined_offer(call, int(aid), reason='declined', agent_next_status=status):
            if (qs.get_agent_status(aid) or {}).get('status') != status:
                qs.set_agent_status(aid, status)
            _forget_wrap_up(qs, aid)
            return status, None
        state = qs.get_agent_status(aid)
        call = call_holding(aid, state)
    if call is not None:
        _note_busy_for_leg(qs, aid, False)
        sid = call.signalwire_call_sid
        if status == 'after-call':
            qs.set_agent_status(aid, 'after-call', current_call_id=sid)
            return 'after-call', None
        if not (state and state.get('status') == 'busy' and state.get('current_call_id') == sid):
            qs.set_agent_status(aid, 'busy', current_call_id=sid)
        if status != 'busy':
            logger.info(f"presence: agent {aid} asked for {status} on call {call.id}; staying busy")
        return 'busy', (None if status == 'busy' else 'on_call')
    if status != 'after-call':
        # A choice of their own ends any wrap-up a call's end started. The
        # page's own wrap-up (after-call) keeps the backstop running.
        _forget_wrap_up(qs, aid)
    _forget_demotion(qs, aid)
    qs.set_agent_status(aid, status)
    _note_busy_for_leg(qs, aid, status == 'busy' and for_leg)
    return status, None


def release_from_call(agent_id, call, *, talking, qs=None):
    """``call`` is over for ``agent_id``. If they're still reserved for it,
    free them: into wrap-up if they were talking on it (dispatch leaves them
    be while they finish up), straight back to Available if it was only
    offered. Returns the status they're left in, or None when they had
    already moved on (another call, a status of their own)."""
    qs = qs or _queue_service()
    if qs is None or agent_id is None or not call.signalwire_call_sid:
        return None
    sid = call.signalwire_call_sid
    aid = str(agent_id)
    state = qs.get_agent_status(aid) or {}
    if state.get('current_call_id') != sid:
        return None
    if state.get('status') == 'after-call':
        # Their tab saw the call end first and started its wrap-up; this
        # ends it if that tab doesn't (closed or reloaded meanwhile).
        if talking:
            _start_wrap_up_backstop(qs, aid, sid)
        return 'after-call'
    if state.get('status') != 'busy':
        return None
    if talking:
        return start_wrap_up(aid, sid, qs=qs)
    qs.set_agent_status(aid, 'available')
    return _unless_browserless(qs, aid, 'available')


def start_wrap_up(agent_id, call_sid, qs=None):
    """``agent_id`` has just stopped talking on ``call_sid``: wrap-up (after-
    call work), out of routing until their page's countdown or the server's
    backstop ends it. A call's end leads here, and so does a handoff (Return
    to queue, a transfer): they were talking until a moment ago. Returns the
    status they're left in."""
    qs = qs or _queue_service()
    aid = str(agent_id)
    qs.set_agent_status(aid, 'after-call', current_call_id=call_sid, reason='wrap_up')
    _start_wrap_up_backstop(qs, aid, call_sid)
    return _unless_browserless(qs, aid, 'after-call')


def leg_left(agent_id, leg_sid):
    """A backup or supervisor line of ``agent_id`` (a backup ring, an
    escalation, Whisper, Barge) left a call's conference. A Busy that was
    only for such a leg (request_status ``for_leg``) ends with it, into
    wrap-up as a call's end does: the page that set it may have gone
    (closed, reloaded, crashed) while another tab stayed, and nothing else
    would free them. Wrap-up rather than Available because the page, if it
    is still there, may be about to ask for wrap-up itself, and an offer in
    between would land mid-handoff. Returns the status they're left in, or
    None."""
    try:
        qs = _queue_service()
        if qs is None:
            return None
        aid = str(agent_id)
        if not _busy_for_leg(qs, aid):
            return None
        state = qs.get_agent_status(aid) or {}
        if (_status_in(qs, aid, state) != 'busy' or call_holding(aid, state) is not None
                or _on_a_leg(aid, besides=leg_sid)):
            return None
        _note_busy_for_leg(qs, aid, False)
        return start_wrap_up(aid, leg_sid, qs=qs)
    except Exception as e:
        logger.warning(f"presence: could not end agent {agent_id}'s Busy after their leg {leg_sid} left: {e}")
        return None


def _unless_browserless(qs, agent_id, left):
    from app.services.agent_sockets import has_browser
    if not has_browser(agent_id):
        # Their browser went with the call: nobody to take the next one
        # (after the disconnect grace; what they had comes back with it).
        return demote_browserless(agent_id, qs=qs) or left
    return left


# ------------------------------------------------- browsers coming and going

def _on_a_leg(agent_id, besides=None):
    """Whether ``agent_id`` is still in a live call's conference as a backup
    or a supervisor (an escalation, Whisper, Barge, Listen), on a line other
    than ``besides`` (one whose leave is being handled, not yet marked). A
    page that lost only its socket keeps its line to the conference; made
    Available, they would be offered calls in the middle of it. True when it
    can't be told."""
    from sqlalchemy import or_
    from app.models import Conference, ConferenceParticipant
    try:
        query = (ConferenceParticipant.query.execution_options(workspace_bypass=True)
                 .join(Conference, Conference.id == ConferenceParticipant.conference_id)
                 .filter(ConferenceParticipant.participant_id == str(agent_id),
                         ConferenceParticipant.participant_type.in_(('backup', 'supervisor')),
                         ConferenceParticipant.left_at.is_(None),
                         ConferenceParticipant.status != 'left',
                         Conference.status == 'active'))
        if besides:
            query = query.filter(or_(ConferenceParticipant.call_sid.is_(None),
                                     ConferenceParticipant.call_sid != besides))
        return query.first() is not None
    except Exception as e:
        logger.warning(f"presence: could not tell whether agent {agent_id} is on a leg: {e}")
        return True


def _busy_for_leg_key(agent_id):
    return f"presence_busy_for_leg:{agent_id}"


def _busy_for_leg(qs, agent_id):
    try:
        return bool(qs.redis.get(_busy_for_leg_key(agent_id)))
    except Exception:
        return False


def _note_busy_for_leg(qs, agent_id, on):
    try:
        if on:
            qs.redis.set(_busy_for_leg_key(agent_id), '1', ex=12 * 60 * 60)
        else:
            qs.redis.delete(_busy_for_leg_key(agent_id))
    except Exception as e:
        logger.warning(f"presence: could not note why agent {agent_id} is busy: {e}")


def _demoted_key(agent_id):
    return f"presence_demoted:{agent_id}"


def _gone_key(agent_id):
    return f"browser_gone:{agent_id}"


def _forget_demotion(qs, agent_id):
    try:
        qs.redis.delete(_demoted_key(agent_id))
    except Exception as e:
        logger.warning(f"presence: could not clear agent {agent_id}'s demotion: {e}")


def _take_demotion(qs, agent_id):
    """The status an agent had when no browser took them Offline, taken (so
    only one restore uses it), or None."""
    key = _demoted_key(agent_id)
    try:
        raw = qs.redis.getdel(key)
    except AttributeError:  # a client without GETDEL
        raw = qs.redis.get(key)
        qs.redis.delete(key)
    if not raw:
        return None
    try:
        was = json.loads(raw)
    except ValueError:
        return None
    return was if isinstance(was, dict) else None


def in_disconnect_grace(agent_id, qs=None):
    """Their last tab went less than DISCONNECT_GRACE_SECONDS ago: a reload
    or a blip may still bring it back, so nothing takes them Offline yet
    (routing passes them by meanwhile)."""
    qs = qs or _queue_service()
    try:
        gone_at = qs.redis.get(_gone_key(agent_id)) if qs is not None else None
        return bool(gone_at) and time.time() - float(gone_at) < DISCONNECT_GRACE_SECONDS
    except Exception:
        return False


def demote_browserless(agent_id, qs=None):
    """The agent has no browser open (agent_sockets), so can't take a call:
    at their desk (Available, wrap-up, Busy with no live call) becomes
    Offline, once any disconnect grace is over. A live call is left to its
    own events: their line drops with the browser, and the conference
    reports it. What they had is remembered, and a browser that comes back
    gets it back (browser_back). Returns the new status, or None."""
    qs = qs or _queue_service()
    if qs is None:
        return None
    aid = str(agent_id)
    if in_disconnect_grace(aid, qs):
        return None
    state = qs.get_agent_status(aid) or {}
    status = _status_in(qs, aid, state)
    if status not in AT_DESK_STATUSES or call_holding(aid, state) is not None:
        return None
    _forget_wrap_up(qs, aid)
    qs.set_agent_status(aid, 'offline', reason='no_browser')
    try:
        qs.redis.set(_demoted_key(aid), json.dumps({
            'status': status, 'current_call_id': state.get('current_call_id'),
            'for_leg': status == 'busy' and _busy_for_leg(qs, aid)}), ex=12 * 60 * 60)
    except Exception as e:
        logger.warning(f"presence: could not note agent {aid}'s demotion: {e}")
    logger.warning(f"presence: agent {aid} has no browser open; {status} -> offline")
    # A tab that connected while this ran found nothing to restore yet.
    from app.services.agent_sockets import has_browser
    if has_browser(aid):
        browser_back(aid)
        return (qs.get_agent_status(aid) or {}).get('status')
    return 'offline'


def tab_closed(agent_id):
    """One of the agent's tabs disconnected. If it was their last, take them
    out of routing after DISCONNECT_GRACE_SECONDS unless one is back by
    then. The grace keeps a network blip mid-call from leaving a busy agent
    Offline for the rest of their shift."""
    from flask import current_app
    from app import socketio
    from app.services.agent_sockets import has_browser
    if has_browser(agent_id):
        return
    try:
        qs = _queue_service()
        if qs is not None:
            qs.redis.set(_gone_key(agent_id), str(time.time()), ex=DISCONNECT_GRACE_SECONDS * 3)
        app = current_app._get_current_object()
        socketio.start_background_task(_after_disconnect, app, str(agent_id))
    except Exception as e:
        logger.warning(f"presence: no disconnect check for agent {agent_id}: {e}")


def _after_disconnect(app, agent_id):
    from app import socketio
    from app.services.agent_sockets import has_browser
    socketio.sleep(DISCONNECT_GRACE_SECONDS)
    with app.app_context():
        try:
            if not has_browser(agent_id):
                demote_browserless(agent_id)
        except Exception as e:
            logger.warning(f"presence: disconnect check for agent {agent_id} failed: {e}")


def browser_back(agent_id):
    """A tab of the agent connected. One taken Offline only because no
    browser was open (a blip longer than the grace, a server restart) gets
    back what they had, wrap-up included; a status they chose since is
    theirs."""
    qs = _queue_service()
    if qs is None:
        return None
    aid = str(agent_id)
    try:
        qs.redis.delete(_gone_key(aid))
        was = _take_demotion(qs, aid)
        if not was or (qs.get_agent_status(aid) or {}).get('status') != 'offline':
            return None
        status, sid = was.get('status'), was.get('current_call_id')
        if status == 'after-call':
            qs.set_agent_status(aid, 'after-call', current_call_id=sid, reason='wrap_up')
            _start_wrap_up_backstop(qs, aid, sid or 'restored')
        elif status == 'busy' and was.get('for_leg') and not _on_a_leg(aid):
            # Busy only for a leg the closed tab held, gone with it; they
            # were Available before it (request_status).
            status = 'available'
            _note_busy_for_leg(qs, aid, False)
            qs.set_agent_status(aid, status, reason='browser_back')
        elif status in AT_DESK_STATUSES:
            qs.set_agent_status(aid, status, reason='browser_back')
        else:
            return None
        logger.info(f"presence: agent {aid}'s browser is back; {status} again")
        return status
    except Exception as e:
        logger.warning(f"presence: could not restore agent {aid}: {e}")
        return None


def sweep_browserless(qs=None):
    """Take every agent at their desk with no browser open out of routing
    (the call watchdog's pass): a server restart closes connections without
    a disconnect, so nothing else would. Not in a process's first moments:
    after a restart the tabs are still reconnecting."""
    from app.services import agent_sockets
    if time.time() - agent_sockets.STARTED_AT < DISCONNECT_GRACE_SECONDS * 2:
        return 0
    qs = qs or _queue_service()
    if qs is None:
        return 0
    demoted = 0
    for status in AT_DESK_STATUSES:
        for aid in list(qs.redis.smembers(f"agents:{status}") or ()):
            if not agent_sockets.has_browser(aid) and demote_browserless(aid, qs=qs) == 'offline':
                demoted += 1
    return demoted


def _wrap_up_key(agent_id):
    return f"wrap_up:{agent_id}"


def _forget_wrap_up(qs, agent_id):
    try:
        qs.redis.delete(_wrap_up_key(agent_id))
    except Exception as e:
        logger.warning(f"presence: could not clear the wrap-up of agent {agent_id}: {e}")


def _start_wrap_up_backstop(qs, agent_id, call_sid):
    from flask import current_app
    from app import socketio
    try:
        qs.redis.setex(_wrap_up_key(agent_id), WRAP_UP_BACKSTOP_SECONDS + 60, call_sid)
        app = current_app._get_current_object()
        socketio.start_background_task(_end_wrap_up, app, agent_id, call_sid)
    except Exception as e:
        logger.warning(f"presence: no wrap-up backstop for agent {agent_id}: {e}")


def _end_wrap_up(app, agent_id, call_sid):
    from app import socketio
    with app.app_context():
        socketio.sleep(WRAP_UP_BACKSTOP_SECONDS)
        try:
            qs = _queue_service()
            if qs is None or qs.redis.get(_wrap_up_key(agent_id)) != call_sid:
                return  # they chose a status of their own, or a later call's wrap-up runs
            if (qs.get_agent_status(agent_id) or {}).get('status') != 'after-call':
                return
            qs.redis.delete(_wrap_up_key(agent_id))
            qs.set_agent_status(agent_id, 'available')
            logger.info(f"presence: agent {agent_id}'s wrap-up after {call_sid} ran out; available")
        except Exception as e:
            logger.warning(f"presence: wrap-up backstop for agent {agent_id} failed: {e}")


def announce(agent_id, status, reason=None):
    """Tell everyone who shows this agent's status that it changed: their own
    tabs (one status per account, not per tab: ``agent_status``) and their
    workspace's screens (``agent_online_status``). Best-effort: a failed
    notification never fails the status write it follows."""
    from app import db, socketio
    from app.models import User
    from app.services.ws_rooms import workspace_room
    try:
        uid = int(agent_id)
    except (TypeError, ValueError):
        logger.warning(f"Presence broadcast skipped: bad agent id {agent_id!r}")
        return
    payload = {'status': status, 'user_id': uid}
    if reason:
        payload['reason'] = reason
    try:
        socketio.emit('agent_status', payload, room=str(uid))
    except Exception as e:
        logger.warning(f"Could not tell agent {uid}'s tabs their status ({status}): {e}")
    try:
        # Dispatch announces mid-transaction; don't flush its pending rows.
        # Unscoped: a call's end runs in its workspace's context, where a
        # platform-user agent (workspace NULL) wouldn't be found.
        with db.session.no_autoflush:
            user = (User.query.execution_options(workspace_bypass=True)
                    .filter_by(id=uid).first())
        if user is None:
            # Fail closed: workspace_room(None) is the default workspace, so a
            # deleted user or a stale Redis key would announce a stranger's
            # presence onto someone else's wallboard.
            logger.warning(f"Presence broadcast skipped: no user {uid} to scope it to")
            return
        socketio.emit('agent_online_status', {'agent_id': uid, 'status': status},
                      room=workspace_room(user.workspace_id))
    except Exception as e:
        logger.warning(f"Could not broadcast presence for agent {uid} ({status}): {e}")
