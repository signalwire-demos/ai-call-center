"""Hold: the caller hears music while the agent steps off the line.

SignalWire has no hold command for a call leg. The documented REST commands
offer only ``calling.ai_hold``/``ai_unhold`` (AI calls), ``calling.hold`` is
answered 200 and ignored, and there is no REST control for a conference
member. So hold is built from two pieces that work the same in both
transports:

- the agent's browser stops sending and receiving audio on its own leg
  (CallFabricContext.holdCall) before it asks for hold, so whatever happens
  here the caller cannot hear the agent;
- the caller's own leg plays a short announcement and the bundled hold music
  on a loop (``calling.play``, ``loop: 0``), stopped on resume with
  ``calling.play.stop``. The play reports to /api/webhooks/play-status, the
  only proof it ran (the REST call answers 200 either way).

State lives in Redis under ``call_hold:{call id}``: the play's control_id
(needed to stop it), who held and when. The timeline gets a hold segment
and the transcript a note.
"""
import json
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime

logger = logging.getLogger(__name__)

# Outlasts any call (call_watchdog tolerates 4h active), so a long hold never
# loses the control_id that stops its music.
HOLD_STATE_TTL_SECONDS = 4 * 60 * 60
# Said when hold starts and again on each pass of the music loop.
HOLD_PROMPT = "Thanks for holding. I'll be right with you."
# 20 s segments (queue_dispatch.HOLD_MUSIC_SECONDS) per pass: the prompt
# comes round about once a minute.
HOLD_MUSIC_REPEATS = 3
CONTROL_ID_PREFIX = 'hold-'
# Starting, resuming and handing off a call's hold, one at a time: a Resume
# landing between a hold's record and its music would stop nothing, drop the
# record, and leave the loop playing with no control_id left to stop it. A
# start or stop makes at most two Calling API requests (10 s deadline each).
LOCK_TTL_SECONDS = 30
LOCK_WAIT_SECONDS = 25


class HoldUnavailable(Exception):
    """Hold state can't be read or written (Redis), so a hold can't be
    started or ended safely."""


class HoldUncertain(Exception):
    """The music may be playing and could not be stopped: the call stays on
    hold (state kept) so the agent's side stays silent until Resume works."""


def hold_key(call_id):
    return f"call_hold:{call_id}"


def lock_key(call_id):
    return f"call_hold_lock:{call_id}"


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def _read_hold(call):
    """The call's hold or None; raises HoldUnavailable when that can't be
    known (no Redis, or the read failed)."""
    redis_client = _redis()
    if redis_client is None:
        raise HoldUnavailable('Hold state is unavailable (Redis).')
    try:
        raw = redis_client.get(hold_key(call.id))
    except Exception as e:
        raise HoldUnavailable(f'Hold state read failed: {e}') from e
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        logger.warning(f"hold: unreadable state for call {call.id}: {raw!r}")
        return None


def hold_state(call):
    """The call's hold, or None when it isn't on hold, has ended, or the
    state can't be read (status display only; resume must not guess)."""
    if call is None or call.ended_at is not None:
        return None
    try:
        return _read_hold(call)
    except HoldUnavailable as e:
        logger.warning(f"hold: {e} (call {call.id})")
        return None


@contextmanager
def _locked(call):
    from app.utils.redis_lock import redis_lock
    redis_client = _redis()
    if redis_client is None:
        raise HoldUnavailable('Hold state is unavailable (Redis).')
    with redis_lock(redis_client, lock_key(call.id), LOCK_TTL_SECONDS, LOCK_WAIT_SECONDS) as held:
        if not held:
            raise HoldUnavailable('The hold on this call is changing. Try again in a moment.')
        yield


def _forget(call):
    try:
        _redis().delete(hold_key(call.id))
    except Exception as e:
        logger.warning(f"hold: could not clear state for call {call.id}: {e}")


def place_on_hold(call, user):
    """Start the hold music on the caller's leg. Returns ``(state, started)``;
    ``started`` is False when the call was already on hold (nothing new is
    played). Raises when the play could not be sent; the call is then not on
    hold."""
    with _locked(call):
        return _place_on_hold(call, user)


def _place_on_hold(call, user):
    from app.services.interaction_timeline import record_hold_started
    from app.services.signalwire_api import get_signalwire_api
    from app.utils.url_utils import get_base_url, signed_webhook_url

    redis_client = _redis()
    if redis_client is None:
        raise HoldUnavailable('Hold needs Redis to remember how to stop the music.')
    state = {
        'control_id': f"{CONTROL_ID_PREFIX}{uuid.uuid4().hex[:16]}",
        'by_user_id': user.id,
        'by': getattr(user, 'name', None) or user.email,
        'since': datetime.utcnow().isoformat(),
    }
    key = hold_key(call.id)
    if not redis_client.set(key, json.dumps(state), nx=True, ex=HOLD_STATE_TTL_SECONDS):
        return hold_state(call) or state, False

    base_url = get_base_url()
    try:
        get_signalwire_api().play_hold(
            call.signalwire_call_sid,
            control_id=state['control_id'],
            prompt=HOLD_PROMPT,
            music_url=f"{base_url}/api/queues/hold-music",
            music_repeats=HOLD_MUSIC_REPEATS,
            status_url=signed_webhook_url(f"{base_url}/api/webhooks/play-status"),
        )
    except Exception as play_error:
        # A timeout or lost reply doesn't mean SignalWire refused: the loop
        # may be playing. Stop it before letting go of its control_id; if
        # even that fails, the call stays on hold (state kept, timeline
        # too) so the agent stays silent and Resume can try again.
        try:
            get_signalwire_api().stop_play(call.signalwire_call_sid, state['control_id'])
        except Exception as stop_error:
            logger.error(
                f"hold: play failed ({play_error}) and stop failed ({stop_error}) "
                f"for call {call.id}; keeping it on hold"
            )
            _record(call, record_hold_started, user.id)
            raise HoldUncertain(str(play_error)) from play_error
        _forget(call)
        raise

    _record(call, record_hold_started, user.id)
    return state, True


def _record(call, recorder, agent_id):
    from app import db
    from app.services.interaction_timeline import best_effort
    best_effort(recorder, call, agent_id)
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"hold: timeline commit failed for call {call.id}: {e}")


def resume(call):
    """Stop the hold music. Returns the hold that ended, or None when the call
    wasn't on hold. Raises when the stop could not be sent, or HoldUnavailable
    when the hold can't be looked up; the call stays on hold either way, so
    the agent's side stays silent and they can try again."""
    with _locked(call):
        return _resume(call)


def _resume(call):
    from app.services.interaction_timeline import record_hold_ended
    from app.services.signalwire_api import get_signalwire_api

    state = _read_hold(call)
    if not state:
        return None
    get_signalwire_api().stop_play(call.signalwire_call_sid, state['control_id'])
    _forget(call)
    # Talk time resumes for the agent who held (a supervisor can end someone
    # else's hold).
    _record(call, record_hold_ended, state.get('by_user_id'))
    return state


def end_hold_for_handoff(call):
    """The call is leaving this agent (return to queue, transfer): stop any
    hold music and drop the hold record, so the next agent neither hears the
    music nor inherits the hold. Raises (record kept) when the hold can't be
    read or the music can't be stopped: the handoff must not go ahead with
    music it can no longer stop. The timeline is the caller's to close."""
    with _locked(call):
        state = _read_hold(call)
        if not state:
            return
        from app.services.signalwire_api import get_signalwire_api
        get_signalwire_api().stop_play(call.signalwire_call_sid, state['control_id'])
        _forget(call)
