"""Stale-call watchdog.

Background sweep that reconciles the DB / Redis queue / Socket.IO state with
reality: it catches whatever the hangup events miss. No call-state webhook
comes for an inbound leg answered by a SWML script. Per SignalWire's docs,
`call_state_url` exists only on legs a script or REST call places (`connect`,
`dial`). The phone number's `call_status_callback_url` is for the cXML
handler, and the SWML webhook resource's `status_callback_url` is for SMS
sent with `reply`/`send_sms`. A `set: {call_state_url}` is only a script
variable. With both number fields pointed at /call-status (with or without
credentials in the URL), a hangup sends nothing, though the same call's
recording-status callbacks arrive.

Every WATCHDOG_INTERVAL_SECONDS (30 s), on one worker (see
_holds_or_acquires_lock), a pass:
  1. takes agents at their desk with no browser open out of routing
     (agent_presence.sweep_browserless);
  2. closes a parked call (waiting, queued, assigned) whose caller has
     stopped fetching the hold cycle (caller_presence.silent_in_hold);
  3. reaps any non-terminal call older than its status's cap in
     STALE_MAX_AGE, unless its ``call_heartbeat:<call_sid>`` key still
     exists (caller_presence.touch refreshes it on every document the
     caller's leg fetches from us).

Reaping goes through ``reap_call``, the teardown every path that closes a
call shares: the call ends and comes off the Redis queue, its agent is freed,
its legs and conference are closed, its leg is hung up, its caller memory is
finalized, and ``call_update`` / ``queue_update`` / ``call_ended`` go to its
workspace.

Every reap is logged at WARNING so it shows in default gunicorn output, which
makes a broken heartbeat easy to spot.
"""

import logging
import uuid
from datetime import datetime
from typing import List

logger = logging.getLogger(__name__)


# Tunables. Kept module-level so tests / ops can override.
WATCHDOG_INTERVAL_SECONDS = 30

# Per-status max age (seconds since created_at) before a non-terminal call is
# considered stale and reaped. This is a safety net: prompt cleanup happens
# via the call-state webhook, the hold segment's queue events and caller
# presence. These caps only catch the rows those missed:
#   - SWML scripts that died without a terminal event
#   - a frontend's optimistic 'active' that never actually bridged
#   - carrier-retry phantoms
# Generous values so we never reap a legitimately-live call.
STALE_MAX_AGE = {
    'pending': 180,    # 3 min: should promote to 'waiting' quickly
    'waiting': 2100,   # 35 min: just past enter_queue wait_time (1800s)
    'queued': 2100,    # alias of waiting in some paths
    'assigned': 900,   # 15 min: assigned but never went active = stuck dispatch
    'active': 14400,   # 4 hr: beyond any realistic call-center call duration
    # AI calls whose session ended with no post-prompt (or a "handed on"
    # outcome whose transfer never ran) would otherwise sit in Active Calls
    # forever.
    'ai_active': 10800,  # 3 hr
    'answered': 10800,
}

# Age is measured from when the call entered its current state, where we
# know it: measured from created_at, a call that reached an agent after a
# long AI conversation would be reaped within seconds of being offered.
_STATE_SINCE = {
    'assigned': 'assigned_at',
    'active': 'answered_at',
}

# A waiting caller ages from the queue stay they are in. From created_at, a
# caller returned to the queue on a call over 35 minutes old would be reaped
# by a sweep that landed before their first fetch back from the conference
# (their heartbeat last refreshed when they joined it).
_QUEUE_STATES = ('waiting', 'queued')

# Redis lock so only one gunicorn worker performs the sweep each interval
# (each worker spawns a watchdog greenlet; without this they all reap the
# same rows at once, with duplicate log lines and wasted work).
# Best-effort: if Redis is down the lock no-ops and every worker
# sweeps, which is still correct (reap_call's claim lets one of them close
# each call), just noisier.
_SWEEP_LOCK_KEY = 'call_watchdog:sweep_lock'


# Waits between further tries at a hangup SignalWire did not take.
HANGUP_RETRY_DELAYS = (5, 15, 30, 60)


def _leg_is_gone(error) -> bool:
    """SignalWire's answer to ending a leg that has already ended."""
    import re
    return bool(re.search(r'Failed to end call: (404|410|422)(?!\d)', str(error)))


def _try_hang_up(call_sid) -> bool:
    """True when the leg is down: ended now, or already gone."""
    from app.services.signalwire_api import get_signalwire_api
    try:
        get_signalwire_api().end_call(call_sid)
        return True
    except Exception as e:
        if _leg_is_gone(e):
            logger.info(f"teardown {call_sid}: leg already gone")
            return True
        logger.warning(f"teardown {call_sid}: hangup not taken: {e}")
        return False


def _retry_hang_up(app, call_sid):
    from app import socketio
    with app.app_context():
        for delay in HANGUP_RETRY_DELAYS:
            socketio.sleep(delay)
            if _try_hang_up(call_sid):
                return
        logger.error(
            f"teardown {call_sid}: the leg could not be hung up after "
            f"{len(HANGUP_RETRY_DELAYS) + 1} tries; it may still be connected")


def _hang_up_leg(call_sid):
    """End the call's leg. The teardown is recorded before this runs and is
    never repeated, so a hangup SignalWire did not take (a timeout, a 5xx)
    is tried again in the background; otherwise the caller stays on a line
    the desktop shows as ended."""
    if _try_hang_up(call_sid):
        return
    try:
        from flask import current_app
        from app import socketio
        socketio.start_background_task(
            _retry_hang_up, current_app._get_current_object(), call_sid)
    except Exception as e:
        logger.error(f"teardown {call_sid}: could not schedule a hangup retry: {e}")


def reap_call(call, *, final_status='ended', end_reason=None,
              hangup_direction=None, end_leg=True) -> bool:
    """Run end-of-call cleanup for one call, once.

    The teardown every path that closes a call goes through: the sweep
    below, a caller who hung up while parked (caller_presence.caller_gone),
    the hold release (``queue_dispatch._release_teardown``), the return
    check (``_return_verify``), the AI's hangup report and the call-status
    webhook. Several can land on one call at once, and if each ran the
    whole teardown and announced it, an agent's screen would be reset
    (``call_ended`` carries ``reset_ui``) after they had moved on.

    So the teardown is claimed first: one conditional UPDATE sets
    ``calls.teardown_completed_at``, and only one contender can (in Postgres
    the others wait on the row lock, then find it set). The claim is on that
    column, not the status: some paths end a call's status without tearing
    anything down, and a status claim would skip their cleanup. A call that
    went live again after its teardown can be claimed again.

    The winner re-reads the row under the claim's lock and works from that,
    not from the instance it was handed, which may be stale: another path
    may have committed a reason meanwhile (the hold release's
    callback_scheduled). A reason on the row is kept, ``end_reason`` is used
    when there is none, and otherwise update_status classifies the end. The
    caller comes off the queue and the agent is freed (and the one who
    started a transfer still in flight) before the end, the legs and the
    conference are saved with the claim, in one commit: once the claim is
    saved every later attempt is turned away, so a Redis failure after it
    would leave the agent Busy on an ended call for good. Failing, nothing
    is saved.
    Then, for the winner only: hang up the leg (``end_leg``; the webhook is
    reporting it gone), the caller's memory, and the events.

    Pass what the caller knows as arguments: the re-read drops unsaved edits
    to ``call``. Returns True when this call tore the call down, False when
    another already had, and None when the teardown couldn't be done (Redis
    unavailable, or the save failed): rolled back, claim and all, so a later
    attempt can make it.

    Only teardowns that come through here are deduplicated: calls,
    conferences, queues and the post-prompt handler announce the ends they
    make themselves.
    """
    from sqlalchemy import DateTime, bindparam, text

    from app import db, socketio
    from app.models import Call, Conference, CallLeg
    from app.services.queue_service import QueueService, dispatch_held
    from app.services.redis_service import get_redis_client

    from app.services import agent_presence

    call_sid = call.signalwire_call_sid
    terminal = {f'term{i}': status for i, status in enumerate(Call.TERMINAL_STATUSES)}
    try:
        claim = db.session.execute(
            text(
                "UPDATE calls SET teardown_completed_at = :now "
                "WHERE id = :id AND (teardown_completed_at IS NULL "
                "OR status NOT IN (%s)) RETURNING id"
                % ', '.join(f':{key}' for key in terminal)
            ).bindparams(bindparam('now', type_=DateTime)),
            {'now': datetime.utcnow(), 'id': call.id, **terminal},
        )
        claimed = claim.fetchone() is not None
        db.session.refresh(call)
    except Exception as e:
        db.session.rollback()
        logger.warning(f"teardown {call_sid}: claim failed: {e}")
        return None
    if not claimed:
        logger.info(f"teardown {call_sid}: already torn down")
        return False

    pre_status = call.status
    # The agent was talking on it (their line joined), not just offered it.
    talking = pre_status in agent_presence.TALKING_STATUSES
    qs, freed = None, []
    try:
        # A transfer in flight: the target is the assigned agent; the agent
        # who started it is still marked busy on this call too, until it's
        # offered. Whichever teardown wins frees them.
        from app.services.call_transfer import transferring_agent
        transferring = transferring_agent(call)
        if hangup_direction and not call.hangup_direction:
            call.hangup_direction = hangup_direction
        # A call some other path already ended keeps its end as recorded.
        if pre_status not in Call.TERMINAL_STATUSES:
            call.update_status(final_status, end_reason=end_reason)
        # Close every active/connecting CallLeg row, not just the first:
        # multi-leg calls otherwise leave the extras stuck 'active'.
        CallLeg.end_all_open(call.id, reason='hangup')
        if call.conference_name:
            conf = Conference.get_active_by_name(call.conference_name)
            if conf:
                conf.end_conference()

        # Off the queue and the agents freed before the commit (see above):
        # any failure here rolls the claim back with the rest.
        redis_client = get_redis_client()
        if redis_client is None:
            raise RuntimeError('Redis unavailable: the queue and the agent are not released')
        qs = QueueService(redis_client)
        # An agent freed to Available is offered the next caller, and that
        # claim commits or rolls back this session: held until the end.
        with dispatch_held() as freed:
            qs.remove_call_from_all_queues(call_sid)
            if call.assigned_agent_id:
                released = agent_presence.release_from_call(
                    call.assigned_agent_id, call, talking=talking, qs=qs)
                if released:
                    logger.info(
                        f"teardown {call_sid}: released agent "
                        f"{call.assigned_agent_id} (was busy on this call) to {released}"
                    )
            # Only if they're still on this call: one who has moved on keeps
            # what they're doing.
            if transferring and transferring != call.assigned_agent_id:
                released = agent_presence.release_from_call(
                    transferring, call, talking=True, qs=qs)
                if released:
                    logger.info(
                        f"teardown {call_sid}: released transferring agent "
                        f"{transferring} to {released}"
                    )
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"teardown {call_sid}: not done, rolled back: {e}")
        _offer_next_callers(qs, freed, call_sid)
        return None

    # And end the leg itself: reaping only the row would leave a caller who
    # is in fact still there (a backstop age cap, a conference nobody
    # watched) connected to a call the system has closed. Errors on a leg
    # that's already gone are expected.
    if end_leg:
        _hang_up_leg(call_sid)

    # A reaped call is still a finished interaction: finalize its
    # caller memory (stats/digest/index; idempotent, never raises).
    try:
        from app.services.contact_enrichment import finalize_call_memory
        finalize_call_memory(call)
    except Exception as e:
        logger.warning(f"teardown {call_sid}: memory finalization failed: {e}")

    # Notify the call's workspace.
    try:
        from app.services.ws_rooms import workspace_room
        room = workspace_room(call.workspace_id)
        call_data = call.to_dict(include_contact=True)
        socketio.emit('call_update', {'call': call_data}, room=room)
        socketio.emit('queue_update', {
            'call': call_data,
            'queue_id': call.queue_id,
            'action': 'ended',
        }, room=room)
        socketio.emit('call_ended', {
            'callId': call.id,
            'call_sid': call_sid,
            'conference_name': call.conference_name,
            'assigned_agent_id': call.assigned_agent_id,
            'reset_ui': True,
        }, room=room)
    except Exception as e:
        logger.warning(f"teardown {call_sid}: socket emit failed: {e}")

    # A banner still offering this call comes down in the offered agent's
    # tabs, through the room it came in on ("The caller hung up before you
    # answered" when it was still ringing).
    if call.assigned_agent_id:
        from app.services.call_offers import withdraw
        withdraw(call.assigned_agent_id, call.id, 'ended')

    logger.warning(
        f"[call_watchdog] tore down {call_sid} (status was {pre_status!r}, "
        f"queue={call.queue_id}, agent={call.assigned_agent_id})"
    )
    # Last, so their screens have this call's end before the next offer.
    _offer_next_callers(qs, freed, call_sid)
    return True


def _offer_next_callers(qs, agent_ids, call_sid):
    """Push-dispatch for the agents a teardown freed to Available (held while
    its transaction was open; see reap_call)."""
    if qs is None:
        return
    for aid in agent_ids:
        try:
            qs._push_dispatch_waiting_call(aid)
        except Exception as e:
            logger.warning(f"teardown {call_sid}: offering agent {aid} the next caller failed: {e}")


def _scan_once(app) -> int:
    """One pass: return count of calls reaped.

    Pushes a fresh app context because this runs in a background greenlet
    that has no implicit context from the request lifecycle.
    """
    from app import db
    from app.models import Call
    from app.services.redis_service import get_redis_client

    reaped = 0
    now = datetime.utcnow()
    with app.app_context():
        redis_client = get_redis_client()

        # Single-worker guard: try to grab the sweep lock for this interval.
        # If another worker holds it, skip this pass entirely.
        if redis_client is not None:
            try:
                got_lock = redis_client.set(
                    _SWEEP_LOCK_KEY, '1', nx=True, ex=WATCHDOG_INTERVAL_SECONDS - 1
                )
                if not got_lock:
                    return 0
            except Exception:
                pass  # Redis hiccup: fall through, every worker sweeps (safe)

        # Agents on record at their desk with no browser open (a server
        # restart closes connections without a disconnect) leave routing.
        try:
            from app.services.agent_presence import sweep_browserless
            demoted = sweep_browserless()
            if demoted:
                logger.warning(f"[call_watchdog] {demoted} agent(s) with no browser open set offline")
        except Exception as e:
            logger.warning(f"[call_watchdog] browserless-agent sweep failed: {e}")

        # Scheduled callbacks whose time has come.
        try:
            from app.services.callback_schedule import announce_due
            announce_due(now)
        except Exception as e:
            db.session.rollback()
            logger.warning(f"[call_watchdog] due-callback pass failed: {e}")

        candidates: List[Call] = (
            db.session.query(Call)
            .filter(Call.status.in_(tuple(STALE_MAX_AGE.keys())))
            .all()
        )

        for call in candidates:
            call_sid = call.signalwire_call_sid
            if not call_sid:
                continue

            # A caller who stopped fetching the hold cycle has hung up
            # (app/services/caller_presence): close it now, not at the age
            # cap, before they're offered to an agent.
            if call.status in ('waiting', 'queued', 'assigned'):
                from app.services import caller_presence
                if caller_presence.silent_in_hold(call):
                    if caller_presence.caller_gone(call, 'stopped fetching the hold cycle'):
                        reaped += 1
                    continue

            max_age = STALE_MAX_AGE.get(call.status)
            if max_age is None:
                continue

            since_field = _STATE_SINCE.get(call.status)
            created = (getattr(call, since_field, None) if since_field else None) or call.created_at or now
            if call.status in _QUEUE_STATES:
                from app.services.interaction_timeline import queue_wait
                stay_since = (queue_wait(call) or (0, None))[1]
                if stay_since is not None:
                    created = max(created, stay_since)
            age = (now - created).total_seconds()
            if age < max_age:
                continue  # not old enough yet: give webhooks time to clean up

            # Fast-skip: the heartbeat key exists while the caller's leg has
            # fetched a document from us within the key's TTL
            # (caller_presence.touch sets it on every fetch), so the call is
            # alive. Don't reap it.
            try:
                if redis_client and redis_client.exists(f"call_heartbeat:{call_sid}"):
                    continue
            except Exception:
                pass

            logger.warning(
                f"[call_watchdog] reaping {call_sid}: status={call.status!r} "
                f"age={age:.0f}s exceeds cap {max_age}s"
            )
            # Counted only when this sweep closed it: another path can get
            # there first.
            if reap_call(call):
                reaped += 1

    return reaped


# Redis key for the cross-worker singleton lock.
_WATCHDOG_LOCK_KEY = 'call_watchdog_lock'
_WATCHDOG_LOCK_TTL = max(30, WATCHDOG_INTERVAL_SECONDS * 3)
# This process's claim on the lock, so a worker refreshes only its own.
_WATCHDOG_OWNER = uuid.uuid4().hex


def _holds_or_acquires_lock(rc) -> bool:
    """Whether this worker is the one that sweeps: it takes the lock when it's
    free and keeps it while it lives (the queue monitor's pattern). Checked
    every pass, not once at boot: after a restart inside the old process's
    TTL (any redeploy) the lock is still taken at startup, and a worker that
    gave up then would leave no watchdog running at all."""
    if rc is None:
        return True  # no Redis: single-worker dev shape
    try:
        if rc.set(_WATCHDOG_LOCK_KEY, _WATCHDOG_OWNER, nx=True, ex=_WATCHDOG_LOCK_TTL):
            return True
        current = rc.get(_WATCHDOG_LOCK_KEY)
        current = current.decode() if isinstance(current, bytes) else current
        if current == _WATCHDOG_OWNER:
            rc.expire(_WATCHDOG_LOCK_KEY, _WATCHDOG_LOCK_TTL)
            return True
        return False
    except Exception as e:
        # A possibly duplicated sweep (idempotent, and _scan_once's sweep
        # lock still dedupes) is better than none.
        logger.warning(f"[call_watchdog] lock check failed ({e}) - sweeping unguarded")
        return True


def _run_loop(app) -> None:
    """Background loop. Runs forever; logs and continues on any error."""
    from app import socketio
    from app.services.redis_service import get_redis_client
    logger.warning(
        f"[call_watchdog] started (interval={WATCHDOG_INTERVAL_SECONDS}s, "
        f"age caps={STALE_MAX_AGE})"
    )
    while True:
        try:
            if _holds_or_acquires_lock(get_redis_client()):
                n = _scan_once(app)
                if n:
                    logger.warning(f"[call_watchdog] swept {n} stale calls this pass")
        except Exception as e:
            # A transient failure must not kill the loop: this is the last
            # safety net for stale rows.
            logger.error(f"[call_watchdog] scan error: {e}", exc_info=True)
        socketio.sleep(WATCHDOG_INTERVAL_SECONDS)


def start(app) -> None:
    """Spawn the watchdog loop as a Socket.IO background task.

    Called once per worker at app startup from app.__init__. Under
    ``gunicorn --workers 4`` every worker runs the loop, but only the holder
    of a Redis lock sweeps (_holds_or_acquires_lock, checked each pass), so
    one worker reaps and another takes over within the lock's TTL if it dies.
    """
    from app import socketio
    socketio.start_background_task(_run_loop, app)
