"""Listen: hearing a call through a SignalWire tap (call_control monitor/start).

One tap per call, shared by everyone listening to it. A tap per Listen
would leave a tap streaming until the call ended whenever the same person
listened twice (another panel, or after a reload), and two people listening
would mean two taps into the call's one audio room, so each would hear
every frame twice.

Redis, per call (SignalWire sid):
- ``tap_control:{sid}``: the call's tap, ``{control_id, started_at}``.
- ``tap_listening:{sid}``: who is listening, one member per listening panel
  (``<user id>:<session>``), scored by when the panel last said so. A panel
  renews itself (``renew``) every LISTENER_RENEW_SECONDS while it plays; one
  silent for LISTENER_STALE_SECONDS has gone (reloaded, closed, crashed) and
  is dropped. The tap stops when the last listener stops or is dropped.
- ``tap_live:{sid}``: kept fresh by the tap relay while audio arrives, which
  also keeps the two above from expiring. A recorded tap with no audio past
  its start-up grace has gone (its stream closed, e.g. on a restart), so the
  next Listen starts another rather than sharing a silent one.
- ``tap_lock:{sid}``: starts and stops of the call's tap, one at a time.

Redis, per listener: ``tap_listener_calls:{user id}``, the calls they may be
listening to, so their own line joining a call (``stop_for_join``) can stop
all of them without a scan. An entry can outlive the listening (a panel
dropped as stale); the per-call list is what counts.
"""
import json
import logging
import time
import uuid
from contextlib import contextmanager

from app.utils.redis_lock import RELEASE_LUA as _RELEASE_LOCK_LUA, redis_lock  # noqa: F401

logger = logging.getLogger(__name__)

TAP_TTL_SECONDS = 2 * 60 * 60
LIVE_TTL_SECONDS = 5
# Tap command to first audio: a tap younger than this counts as live.
START_GRACE_SECONDS = 10
# A listening panel renews itself this often (ObserverControls); one not
# heard from for the stale window has gone.
LISTENER_RENEW_SECONDS = 30
LISTENER_STALE_SECONDS = 90
# A start or stop makes at most three Calling API requests (replacing a
# quiet tap: stop it, start one, stop that one if its reply is lost), each
# with signalwire_api's 10 s deadline. The lock outlasts all three; a
# request waits for it less, and is told the Listen is busy.
LOCK_TTL_SECONDS = 45
LOCK_WAIT_SECONDS = 25


class ListenBusy(Exception):
    """The call's tap is being started or stopped by another request."""


def _control_key(sid):
    return f"tap_control:{sid}"


def _listeners_key(sid):
    return f"tap_listening:{sid}"


def _live_key(sid):
    return f"tap_live:{sid}"


def _lock_key(sid):
    return f"tap_lock:{sid}"


def _member(user_id, session):
    return f"{user_id}:{session or 'page'}"


def _user_calls_key(user_id):
    return f"tap_listener_calls:{user_id}"


@contextmanager
def _lock(redis_client, sid, wait=None):
    with redis_lock(redis_client, _lock_key(sid), LOCK_TTL_SECONDS,
                    LOCK_WAIT_SECONDS if wait is None else wait) as held:
        if not held:
            raise ListenBusy(sid)
        yield


def _record(redis_client, sid):
    try:
        raw = redis_client.get(_control_key(sid))
        record = json.loads(raw) if raw else None
    except Exception:
        return None
    return record if isinstance(record, dict) and record.get('control_id') else None


def _prune(redis_client, sid, now):
    """Drop the panels not heard from within the stale window."""
    redis_client.zremrangebyscore(_listeners_key(sid), '-inf', now - LISTENER_STALE_SECONDS)


def _stop_tap(redis_client, sid, sw_api):
    """The call has no listeners left: stop its tap. Returns whether it was
    stopped. Its record goes only once it has: a stop that fails keeps it,
    so the relay's next check tries again and a Listen meanwhile shares the
    tap still streaming instead of starting a second one."""
    record = _record(redis_client, sid)
    if record is None:
        return False
    try:
        sw_api.stop_tap(sid, record['control_id'])
    except Exception as e:
        logger.warning(f"listen: stopping the tap of {sid} failed, kept to try again: {e}")
        return False
    redis_client.delete(_control_key(sid))
    return True


def mark_live(redis_client, sid):
    """The tap relay is receiving this call's audio: the tap, and the list
    of who is listening, last as long as it does."""
    try:
        redis_client.set(_live_key(sid), '1', ex=LIVE_TTL_SECONDS)
        redis_client.expire(_control_key(sid), TAP_TTL_SECONDS)
        redis_client.expire(_listeners_key(sid), TAP_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"listen: could not mark the tap of {sid} live: {e}")


def mark_closed(redis_client, sid):
    """The tap relay's stream for this call closed."""
    try:
        redis_client.delete(_live_key(sid))
    except Exception as e:
        logger.warning(f"listen: could not mark the tap of {sid} closed: {e}")


def stop_if_unheard(redis_client, sid, sw_api_factory, now=None):
    """The tap relay, while audio flows: if every panel listening has gone
    without a Stop (reloaded, closed), stop the tap rather than stream it
    to nobody until the call ends. Skips a round when the lock is taken.
    Returns whether it stopped the tap."""
    now = time.time() if now is None else now
    try:
        with _lock(redis_client, sid, wait=0):
            _prune(redis_client, sid, now)
            if redis_client.zcard(_listeners_key(sid)):
                return False
            return _stop_tap(redis_client, sid, sw_api_factory())
    except ListenBusy:
        return False
    except Exception as e:
        logger.warning(f"listen: could not check who is listening to {sid}: {e}")
        return False


def _ensure_tap(redis_client, sid, tap_uri, sw_api, now):
    """The call's tap, started if there is none or the recorded one has gone
    quiet (no audio past its start-up grace: its stream closed, e.g. on a
    restart). Returns ``(control_id, started)``. Under the call's lock."""
    record = _record(redis_client, sid)
    if record is not None and (redis_client.get(_live_key(sid))
                               or now - float(record.get('started_at') or 0) < START_GRACE_SECONDS):
        return record['control_id'], False
    if record is not None:
        # Stopped in case it isn't gone after all.
        try:
            sw_api.stop_tap(sid, record['control_id'])
        except Exception as e:
            logger.info(f"listen: stopping the silent tap of {sid} failed (normally already gone): {e}")
    redis_client.delete(_control_key(sid))
    control_id = str(uuid.uuid4())
    # On record before it's sent. A reply lost (a timeout, a 5xx) can come
    # from a tap that did start, and with no record of its id nothing could
    # stop it: it would stream to nobody, and the next Listen would start a
    # second one and play the call twice.
    redis_client.set(_control_key(sid), json.dumps({'control_id': control_id, 'started_at': now}),
                     ex=TAP_TTL_SECONDS)
    try:
        sw_api.tap_call(sid, tap_uri, control_id=control_id, direction='both')
    except Exception:
        try:
            sw_api.stop_tap(sid, control_id)
            redis_client.delete(_control_key(sid))
        except Exception as e:
            # Kept without a start-up grace: the relay stops it if it
            # streams to nobody, and the next Listen shares it if it
            # streams or replaces it if it doesn't.
            logger.info(f"listen: tap of {sid} unconfirmed and not stopped, kept on record: {e}")
            redis_client.set(_control_key(sid), json.dumps({'control_id': control_id, 'started_at': 0}),
                             ex=TAP_TTL_SECONDS)
        raise
    return control_id, True


def start(call, user_id, session, tap_uri, sw_api, redis_client, now=None):
    """One of ``user_id``'s panels (``session``) listens to ``call``: share
    its tap, or start one. Returns ``(control_id, started, joined)``:
    ``joined`` is False for a panel already listening. Raises ListenBusy if
    another request's start or stop of the tap outlasts the wait."""
    sid = call.signalwire_call_sid
    with _lock(redis_client, sid):
        now = time.time() if now is None else now
        _prune(redis_client, sid, now)
        joined = bool(redis_client.zadd(_listeners_key(sid), {_member(user_id, session): now}))
        redis_client.expire(_listeners_key(sid), TAP_TTL_SECONDS)
        try:
            control_id, started = _ensure_tap(redis_client, sid, tap_uri, sw_api, now)
        except Exception:
            redis_client.zrem(_listeners_key(sid), _member(user_id, session))
            raise
        redis_client.sadd(_user_calls_key(user_id), sid)
        redis_client.expire(_user_calls_key(user_id), TAP_TTL_SECONDS)
        return control_id, started, joined


def renew(call, user_id, session, tap_uri, sw_api, redis_client, now=None):
    """A playing panel says it is still listening. Only a panel already
    listening is renewed: a renewal that lands after its Stop (sent before
    it, answered after) must not make it a listener again. For one that is,
    a tap that has gone quiet (its stream closed mid-call) is started again,
    or the panel would wait on a silent one. Returns whether the panel is
    listening."""
    sid = call.signalwire_call_sid
    member = _member(user_id, session)
    with _lock(redis_client, sid):
        now = time.time() if now is None else now
        if redis_client.zscore(_listeners_key(sid), member) is None:
            return False
        # XX: refresh only a member still there. A join takes it out without
        # this lock (stop_everywhere, when the lock is busy), and a plain
        # zadd landing after that would bring the listener back.
        redis_client.zadd(_listeners_key(sid), {member: now}, xx=True)
        if redis_client.zscore(_listeners_key(sid), member) is None:
            return False
        redis_client.expire(_listeners_key(sid), TAP_TTL_SECONDS)
        # The index too, or a Listen kept going past its expiry can't be
        # found when they join a call.
        redis_client.sadd(_user_calls_key(user_id), sid)
        redis_client.expire(_user_calls_key(user_id), TAP_TTL_SECONDS)
        _ensure_tap(redis_client, sid, tap_uri, sw_api, now)
        return True


def _members_of(redis_client, sid, user_id):
    prefix = f"{user_id}:"
    return [m for m in (redis_client.zrange(_listeners_key(sid), 0, -1) or ()) if str(m).startswith(prefix)]


def listening(call, user_id, redis_client, session=None):
    """Whether ``user_id`` (that panel, given ``session``) is listening."""
    sid = call.signalwire_call_sid
    try:
        if session:
            return redis_client.zscore(_listeners_key(sid), _member(user_id, session)) is not None
        return bool(_members_of(redis_client, sid, user_id))
    except Exception:
        return False


def stop(call, user_id, sw_api, redis_client, session=None, now=None):
    """That panel of ``user_id``'s stops listening (all their panels, with
    no ``session``: they are taking the call themselves, or reloaded and
    lost track). The last listener out stops the tap. Returns whether a
    tap was stopped."""
    return _stop(call.signalwire_call_sid, user_id, sw_api, redis_client, session, now)


def _stop(sid, user_id, sw_api, redis_client, session=None, now=None):
    with _lock(redis_client, sid):
        members = [_member(user_id, session)] if session else _members_of(redis_client, sid, user_id)
        if members:
            redis_client.zrem(_listeners_key(sid), *members)
        if not _members_of(redis_client, sid, user_id):
            redis_client.srem(_user_calls_key(user_id), sid)
        _prune(redis_client, sid, time.time() if now is None else now)
        if redis_client.zcard(_listeners_key(sid)):
            return False
        return _stop_tap(redis_client, sid, sw_api)


def stop_everywhere(user_id, sw_api, redis_client, now=None):
    """Every panel of ``user_id``'s stops listening, on every call. Returns
    the sids of the calls they were listening to."""
    left = []
    for raw in redis_client.smembers(_user_calls_key(user_id)) or ():
        sid = raw.decode() if isinstance(raw, bytes) else raw
        if not _members_of(redis_client, sid, user_id):
            redis_client.srem(_user_calls_key(user_id), sid)
            continue
        try:
            _stop(sid, user_id, sw_api, redis_client, now=now)
        except ListenBusy:
            # Someone else is starting or stopping the call's tap. Their
            # listening ends anyway (one atomic removal, so their renewal
            # says so); only the tap command waits, and the relay stops a
            # tap nobody is listening to (stop_if_unheard).
            members = _members_of(redis_client, sid, user_id)
            if members:
                redis_client.zrem(_listeners_key(sid), *members)
            redis_client.srem(_user_calls_key(user_id), sid)
        left.append(sid)
    return left


def stop_for_join(user_id):
    """``user_id``'s own line is joining a call (they answered one, took one
    over, barged in): they hear that call on it, so each Listen of theirs
    stops rather than playing over it, on any call. A Listen leaves them
    Available, so routing can offer them a call mid-listen; this is what
    happens when they take it. Runs in the background so the join's SWML
    isn't held up by the Calling API. Their panels hear 'listen_ended'."""
    from flask import current_app
    from app import socketio
    socketio.start_background_task(_stop_for_join, current_app._get_current_object(), user_id)


def _stop_for_join(app, user_id):
    with app.app_context():
        from app import socketio
        from app.models import Call, User
        from app.services.callcenter_socketio import emit_call_event
        from app.services.redis_service import get_redis_client
        from app.services.signalwire_api import get_signalwire_api
        try:
            sids = stop_everywhere(user_id, get_signalwire_api(), get_redis_client())
        except Exception as e:
            logger.warning(f"listen: could not stop the listening of {user_id} as they joined a call: {e}")
            return
        if not sids:
            return
        user = User.query.execution_options(workspace_bypass=True).filter_by(id=int(user_id)).first()
        for sid in sids:
            call = Call.find_by_sid(sid)
            socketio.emit('listen_ended', {
                'call_id': call.id if call else None,
                'call_sid': sid,
                'reason': 'joined_a_call',
            }, room=str(user_id))
            if call:
                emit_call_event(call.id, 'monitor', {
                    'action': 'stop',
                    'monitor_type': 'tap',
                    'agent': user.email if user else None,
                    'reason': 'joined_a_call',
                }, sid)
