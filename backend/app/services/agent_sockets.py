"""Which agents have a browser open.

Each signed-in tab holds a Socket.IO connection, recorded in
``user:{id}:clients``. A tab that closes is noticed (the disconnect handler),
but a server process that stops takes its connections with it and runs no
handler. Left alone, their ids would stay in the set for good, so an agent
whose browser was gone would still look connected, stay Available, and every
offer to them would cost a caller 25 s.

So each connection records the server process that holds it
(``socket_owner:{sid}``), each process keeps a short-lived heartbeat
(``socket_worker:{id}``), and a connection whose process has stopped beating
is gone. Each beat also re-records the connections the process holds, so a
beat that lapsed (Redis unreachable for a minute) costs nothing once it's
back; a record no beat refreshes (its connection closed while Redis couldn't
be told) expires by itself.

The workspace client sets the wallboard reads (``ws_clients:{id}``) are kept
the same way (in_set). A closing connection is taken out of every set that
lists it by the process that held it, which knows which those are (forget),
so a disconnect never has to search the keyspace for them.
"""
import logging
import threading
import time
import uuid

logger = logging.getLogger(__name__)

# This server process (each gunicorn worker imports its own).
WORKER_ID = uuid.uuid4().hex
STARTED_AT = time.time()
WORKER_BEAT_SECONDS = 20
WORKER_TTL_SECONDS = 60
OWNER_TTL_SECONDS = 2 * WORKER_TTL_SECONDS

# The connections this process holds: sid -> user id.
_held = {}
# The other sets each of them is in (workspace client sets): sid -> keys.
_held_sets = {}
_held_lock = threading.Lock()


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def _owner_key(sid):
    return f"socket_owner:{sid}"


def _worker_key(worker_id):
    return f"socket_worker:{worker_id}"


def clients_key(user_id):
    return f"user:{user_id}:clients"


def _synthetic_key(user_id):
    return f"agent_synthetic:{user_id}"


def _record(rc, sid, user_id):
    """Returns whether the user's set lacked it (a check had dropped it)."""
    # Owner first: a liveness check between the two must not prune it.
    rc.set(_owner_key(sid), WORKER_ID, ex=OWNER_TTL_SECONDS)
    return bool(rc.sadd(clients_key(user_id), sid))


def beat(redis_client=None):
    """This process is alive: refresh its heartbeat and re-record the
    connections it holds. Returns the users whose record had lost one."""
    rc = redis_client or _redis()
    if rc is None:
        return set()
    rc.set(_worker_key(WORKER_ID), '1', ex=WORKER_TTL_SECONDS)
    lost = set()
    # Under the lock: a connection forgotten meanwhile (forget) can't be
    # written back after its record was removed.
    with _held_lock:
        for sid, user_id in _held.items():
            if _record(rc, sid, user_id):
                lost.add(user_id)
        for sid, keys in _held_sets.items():
            rc.set(_owner_key(sid), WORKER_ID, ex=OWNER_TTL_SECONDS)
            for key in keys:
                rc.sadd(key, sid)
    return lost


def start_heartbeat(app):
    """Beat now, before the first connection arrives, then every
    WORKER_BEAT_SECONDS for as long as the process runs."""
    from app import socketio
    try:
        beat()
    except Exception as e:
        logger.warning(f"socket heartbeat: first beat failed: {e}")
    socketio.start_background_task(_heartbeat_loop, app)


def _heartbeat_loop(app):
    from app import socketio
    while True:
        socketio.sleep(WORKER_BEAT_SECONDS)
        try:
            with app.app_context():
                lost = beat()
                if lost:
                    # Their tabs were open all along: give back anything a
                    # check made of them while the record was missing.
                    from app.services.agent_presence import browser_back
                    for user_id in lost:
                        browser_back(user_id)
        except Exception as e:
            logger.warning(f"socket heartbeat failed: {e}")


def connected(sid, user_id):
    """A tab of ``user_id`` connected to this process."""
    if not sid:
        return
    with _held_lock:
        _held[sid] = str(user_id)
        rc = _redis()
        if rc is not None:
            _record(rc, sid, user_id)


def in_set(sid, key):
    """A connection of this process joined the Redis set ``key`` (a
    workspace's client set): each beat keeps it there and forget takes it
    out. Best-effort: if Redis can't be told now, the next beat tells it."""
    if not sid:
        return
    with _held_lock:
        _held_sets.setdefault(sid, set()).add(key)
        try:
            rc = _redis()
            if rc is not None:
                rc.set(_owner_key(sid), WORKER_ID, ex=OWNER_TTL_SECONDS)
                rc.sadd(key, sid)
        except Exception as e:
            logger.warning(f"could not record socket {sid} in {key}: {e}")


def out_of_set(sid, key):
    """A connection of this process left the Redis set ``key``."""
    with _held_lock:
        keys = _held_sets.get(sid)
        if keys is not None:
            keys.discard(key)
            if not keys:
                del _held_sets[sid]
        try:
            rc = _redis()
            if rc is not None and sid:
                rc.srem(key, sid)
        except Exception as e:
            logger.warning(f"could not remove socket {sid} from {key}: {e}")


def forget(sid):
    """A connection closed: this process stops holding it whatever Redis
    says, and takes it out of its user's set and every set it joined.
    Returns the id of the user it was signed in as, or None. Whatever
    Redis couldn't be told now is dropped later: no beat refreshes it, so
    its owner record expires and checks remove it as gone."""
    with _held_lock:
        user_id = _held.pop(sid, None)
        keys = _held_sets.pop(sid, ())
        try:
            rc = _redis()
            if rc is not None and sid:
                # The sets first: an owner record left behind must not keep
                # a listed connection looking open.
                if user_id is not None:
                    rc.srem(clients_key(user_id), sid)
                for key in keys:
                    rc.srem(key, sid)
                rc.delete(_owner_key(sid))
        except Exception as e:
            logger.warning(f"could not remove the record of socket {sid}: {e}")
    return user_id


def live_in(key, redis_client=None):
    """How many of the connections listed in the Redis set ``key`` are
    held by a running process. The others are removed on the way: a
    process that stopped ran no disconnect handler for them."""
    rc = redis_client or _redis()
    if rc is None:
        raise RuntimeError('no Redis client')
    alive = 0
    for sid in list(rc.smembers(key) or ()):
        owner = rc.get(_owner_key(sid))
        if owner and rc.exists(_worker_key(owner)):
            alive += 1
        else:
            rc.srem(key, sid)
            rc.delete(_owner_key(sid))
    return alive


def live_tabs(user_id):
    """How many of this user's tabs are connected. Connections whose
    process has stopped are dropped on the way. A synthetic test agent
    (testing harness: a leg with no browser) counts as one."""
    rc = _redis()
    if rc is None:
        raise RuntimeError('no Redis client')
    if rc.exists(_synthetic_key(user_id)):
        return 1
    return live_in(clients_key(user_id), rc)


def has_browser(user_id):
    """Whether the agent has a tab open. True when it can't be told (Redis
    unreadable): unsure is not a reason to take them out of routing."""
    try:
        return live_tabs(user_id) > 0
    except Exception as e:
        logger.warning(f"socket liveness unreadable for user {user_id}: {e}")
        return True


def mark_synthetic(user_id, seconds=12 * 60 * 60):
    """A testing-harness agent: no browser, but routable."""
    rc = _redis()
    if rc is not None:
        rc.set(_synthetic_key(user_id), '1', ex=seconds)
