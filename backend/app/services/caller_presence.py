"""Where a parked caller is, and whether they're still there.

No call-state webhook comes for an inbound leg answered by a SWML script
(see app/services/call_watchdog), so on its own a caller who hung up while
waiting would stay 'waiting', and be offered to agents first, until the
watchdog's age cap. The events the caller's leg does produce stand in:

- On hold, the caller waits in SignalWire's queue (``enter_queue``, one
  segment of each hold-cycle document: app/services/queue_dispatch), whose
  ``status_url`` reports ``leave`` the moment they hang up.
- In a conference, the caller's own join reports participant-leave
  (``status_callback``).

Both events are also what a move looks like: a hold segment ends with a
leave when its wait runs out or when an agent's Answer moves the caller, and
a conference leave when we move them out of it. Our moves always load a
document by URL, so a live leg fetches its next one within a second or two,
and every document it fetches is proof of life (``touch``). A leave with no
fetch within ``LEAVE_GRACE_SECONDS`` is a hangup.

The fetches are also the backstop for the moments outside both: the hold
cycle fetches every ~25 s, so a caller in it who has gone
``HOLD_SILENCE_SECONDS`` without a fetch has hung up (a hangup during an
announcement, the greeting or a position announcement, which plays outside
the queue).

``caller_gone`` closes the call either way (app/services/call_watchdog
reap_call: dequeue, release the agent, close legs, withdraw banners).
"""
import json
import logging
import time

logger = logging.getLogger(__name__)

SEEN_TTL_SECONDS = 60 * 60
# The hold cycle fetches once per announcement and music segment (~25 s);
# two missed fetches and a margin.
HOLD_SILENCE_SECONDS = 75
LEAVE_GRACE_SECONDS = 8
FETCH_RACE_SECONDS = 3
# The watchdog's existing liveness key (call_watchdog skips a row while it
# exists); kept in step so its age caps never reap a caller we can see.
HEARTBEAT_TTL_SECONDS = 90


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def _seen_key(sid):
    return f"call_seen:{sid}"


def touch(call_sid, where):
    """The caller's leg just fetched a document: alive, now ``where``
    ('hold' = the hold cycle, 'conference' = joined/joining the
    interaction conference). Returns the fetch's time as recorded (it
    identifies this fetch to ``caller_left_hold``), or None if it wasn't."""
    redis_client = _redis()
    if redis_client is None or not call_sid:
        return None
    at = time.time()
    try:
        redis_client.set(_seen_key(call_sid), json.dumps({'at': at, 'where': where}),
                         ex=SEEN_TTL_SECONDS)
        redis_client.set(f"call_heartbeat:{call_sid}", '1', ex=HEARTBEAT_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"presence: touch failed for {call_sid}: {e}")
        return None
    return at


def _read_seen(call_sid):
    """The last fetch's ``{'at', 'where'}`` (None: never seen). Raises when
    it can't be read: unknown is not the same as gone."""
    redis_client = _redis()
    if redis_client is None:
        raise RuntimeError('no Redis client')
    raw = redis_client.get(_seen_key(call_sid))
    data = json.loads(raw) if raw else None
    return data if isinstance(data, dict) else None


def seen(call_sid):
    """``{'at': epoch, 'where': ...}`` from the last fetch, or None (never
    seen, or unreadable: the callers here treat both as 'not sure')."""
    if not call_sid:
        return None
    try:
        return _read_seen(call_sid)
    except Exception as e:
        logger.warning(f"presence: read failed for {call_sid}: {e}")
        return None


def fetched_since(call_sid, at):
    """Whether the leg fetched a document at or after ``at`` (less the margin
    for a fetch racing the event that set ``at``). None when presence can't
    be read: unknown is not the same as gone."""
    try:
        last = _read_seen(call_sid)
    except Exception as e:
        logger.warning(f"presence: read failed for {call_sid}: {e}")
        return None
    last_at = float(last.get('at') or 0) if last else 0.0
    return last_at >= float(at) - FETCH_RACE_SECONDS


def silent_in_hold(call, now=None):
    """The caller was last seen in the hold cycle and has stopped fetching
    it: they hung up. False when unsure (never seen, or elsewhere)."""
    last = seen(call.signalwire_call_sid) if call is not None else None
    if not last or last.get('where') != 'hold':
        return False
    return ((now or time.time()) - float(last.get('at') or 0)) > HOLD_SILENCE_SECONDS


def caller_left_conference(call):
    """The caller's leg left the interaction conference (participant-leave).
    Check after the grace whether it fetched its next document."""
    _schedule_leave_check(call, 'conference', left_at=time.time())


def caller_left_hold(call, *, left_at=None, segment_seen_at=None):
    """The caller's leg left SignalWire's queue (``enter_queue`` reported
    ``leave``): the hold segment's wait ran out, an Answer moved them, or they
    hung up. Check after the grace whether it fetched its next document.

    ``segment_seen_at`` is the recorded time of the fetch that served the
    segment (``touch``; it rides the segment's status URL): any later fetch
    is the leg moving on, with no clocks to compare. Without it, a fetch
    near the leave counts, as for a conference (``left_at``, SignalWire's own
    leave time, or now if that's later: the more forgiving of the two)."""
    anchor = time.time() if not left_at else min(time.time(), float(left_at))
    _schedule_leave_check(call, 'hold', left_at=anchor, since=segment_seen_at)


def _schedule_leave_check(call, where, *, left_at, since=None):
    from flask import current_app
    from app import socketio
    try:
        app = current_app._get_current_object()
        socketio.start_background_task(_after_leave, app, call.signalwire_call_sid, call.workspace_id,
                                       left_at, where, since)
    except Exception as e:
        logger.warning(f"presence: could not schedule the leave check for {call.signalwire_call_sid}: {e}")


def _after_leave(app, sid, workspace_id, left_at, where='conference', since=None):
    from app import socketio
    from app.models import Call
    from app.tenancy import workspace_context
    with app.app_context():
        socketio.sleep(LEAVE_GRACE_SECONDS)
        try:
            last = _read_seen(sid)
        except Exception as e:
            # Can't tell whether they fetched since: hanging up a caller who
            # may be holding is worse than leaving it to the watchdog.
            logger.warning(f"presence: leave check for {sid} skipped, presence unreadable: {e}")
            return
        last_at = float(last.get('at') or 0) if last else 0.0
        if since is not None:
            # A fetch after the one that served the segment: moved on.
            if last_at > float(since) + 0.001:
                return
        # The leave event and the leg's next fetch race (two HTTP requests
        # from SignalWire), so a fetch from just before the leave arrived
        # counts too. (A caller who hangs up within that window of joining is
        # missed here; by then an agent is on the line, and sees it.)
        elif last_at >= left_at - FETCH_RACE_SECONDS:
            return  # it fetched its next document: moved on, not gone
        with workspace_context(workspace_id):
            call = Call.find_by_sid(sid)
            if call is None:
                return
            from app.services.queue_dispatch import END_REASON_CALLBACK_SCHEDULED
            if call.end_reason == END_REASON_CALLBACK_SCHEDULED:
                # Being released with the callback promise: its teardown
                # closes the call once the goodbye has played.
                return
            where_text = 'the queue' if where == 'hold' else 'the conference'
            caller_gone(call, f'left {where_text} and never came back')


PARKED_STATUSES = ('waiting', 'queued', 'assigned')


def _released_key(sid):
    return f"call_released:{sid}"


def note_released(call_sid):
    """We are ending this caller's line ourselves (a hold release plays its
    goodbye, then hangs up): its end is not the caller hanging up."""
    redis_client = _redis()
    if redis_client is None or not call_sid:
        return
    try:
        redis_client.set(_released_key(call_sid), '1', ex=5 * 60)
    except Exception as e:
        logger.warning(f"presence: could not note the release of {call_sid}: {e}")


def line_ended(call):
    """SignalWire reported the caller's call over: the live transcription the
    queue starts on the caller's leg reports ``channel_data.call_end_date``
    (0 while the call is live) on what it sends after the call ends: its
    conversation_log ~14 s later, and any utterances still being flushed
    within a second.

    Closes a caller parked with us (holding, or offered to an agent) whose
    line ended: the one hangup the queue's leave can't report is during an
    announcement or the greeting, which play outside the queue. A caller in
    a conversation has the conference's leave; a call we're releasing
    ourselves (``note_released``) is closed by its own teardown."""
    if call is None or call.ended_at is not None or call.status in call.TERMINAL_STATUSES:
        return
    if call.status not in PARKED_STATUSES or call.end_reason is not None:
        return
    redis_client = _redis()
    try:
        if redis_client is not None and redis_client.get(_released_key(call.signalwire_call_sid)):
            return
    except Exception as e:
        logger.warning(f"presence: release check failed for {call.signalwire_call_sid}: {e}")
        return
    caller_gone(call, 'their line ended (the call-end transcription event)')


def caller_gone(call, why):
    """The caller hung up while parked (or talking): close the call. True
    when this closed it (another teardown can get there first)."""
    if call is None or call.ended_at is not None or call.status in call.TERMINAL_STATUSES:
        return False
    from app.services.call_watchdog import reap_call
    logger.warning(f"presence: caller of call {call.id} is gone ({why}); closing it")
    return reap_call(call, hangup_direction='caller')
