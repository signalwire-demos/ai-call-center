"""
Call Center WebSocket Events
Handles real-time updates for agents, queues, and calls
"""

from flask_socketio import emit, join_room, leave_room
from flask import request
from app import socketio, db
from app.utils.jwt_utils import verify_token
from app.models import User, Call
from app.services.redis_service import get_redis_client
import json
import logging
import uuid
from datetime import datetime

logger = logging.getLogger(__name__)


def emit_call_update(call):
    """Emit a call update event to all relevant listeners.

    This notifies the frontend of call status changes so the UI updates in real-time.
    """
    if not call:
        return

    # Convert call to dict for emission
    call_data = call.to_dict() if hasattr(call, 'to_dict') else {
        'id': call.id,
        'status': call.status,
        'handler_type': call.handler_type,
        'from_number': call.from_number,
        'destination': call.destination,
        'signalwire_call_sid': call.signalwire_call_sid,
    }

    logger.info(f"Emitting call_update for call {call.id}, status: {call.status}")

    # Workspace room: everyone in the call's workspace (owner, assigned
    # agent, their supervisors/colleagues) gets the update; nobody outside
    # it ever does. In clone-and-own every authenticated socket is in the
    # single ws:1 room, so the whole floor gets it.
    from app.services.ws_rooms import workspace_room
    socketio.emit('call_update', {'call': call_data}, room=workspace_room(call.workspace_id))

    # Emit to the call-specific room if there's a call SID
    if call.signalwire_call_sid:
        socketio.emit('call_update', {'call': call_data}, room=call.signalwire_call_sid)

def emit_call_event(call_id, event_type, data, call_sid=None):
    """Emit a structured call event for the live event stream.

    Used by call_control.py, webhooks.py, calls.py to send real-time events
    that populate the Call Event Stream panel in the frontend.

    Args:
        call_id: Database call ID
        event_type: Category (state_change, hold, record, play, dtmf, monitor, conference, ai_tool_call, sentiment, transcription)
        data: Event-specific payload dict
        call_sid: Optional SignalWire call SID. Targets the call-specific
            room, rides the payload so sid-keyed consumers can filter on
            it, and backs up workspace resolution when call_id is not a
            database id.
    """
    event = {
        # Identity for the same logical event across the two emits below. A
        # viewer with a call open sits in both the call room and its workspace
        # room, so it receives this object twice; consumers dedupe on this id
        # rather than rendering the call's whole event stream doubled.
        'event_id': str(uuid.uuid4()),
        'call_id': call_id,
        # Both ids ride the payload so a consumer can filter on whichever
        # one it holds. Backend producers key `call_id` by DB id (the
        # workspace resolution below depends on that), but the contact view
        # mounts CallEventStream with the SignalWire sid, and a sid-keyed
        # consumer needs this field to match anything.
        'call_sid': call_sid,
        'event_type': event_type,
        'data': data,
        'timestamp': datetime.utcnow().isoformat(),
    }
    # Emit to call-specific room (authorized joiners only)
    if call_sid:
        socketio.emit('call_event', event, room=call_sid)

    # Workspace room: supervisor panels in the call's workspace get the
    # event stream; other workspaces never do. An unresolvable call falls
    # back to the default workspace's room: in clone-and-own that is the
    # whole floor; in hosted mode only platform operators sit in ws:1, so
    # nothing leaks to visitors.
    from app.services.ws_rooms import workspace_room
    try:
        owner_call = Call.query.get(int(call_id)) if str(call_id).isdigit() else None
        # Producers that only hold the SignalWire sid (SWAIG/AI telemetry)
        # would otherwise fall through to the default workspace's room,
        # which in hosted mode is platform operators only, so the visitor
        # who owns the call would never see their own call's events.
        if owner_call is None and call_sid:
            owner_call = Call.find_by_sid(str(call_sid))
    except Exception:
        owner_call = None
    ws_id = owner_call.workspace_id if owner_call is not None else None
    socketio.emit('call_event', event, room=workspace_room(ws_id))
    logger.debug(f"Call event emitted: {event_type} for call {call_id}")


def emit_ai_tool_call(call_id, function_name, arguments=None, call_sid=None,
                      source=None, epoch_time=None):
    """Emit an ``ai_tool_call`` event for one SWAIG/AI tool invocation.

    A thin shape-fixing wrapper over :func:`emit_call_event` so every producer
    of this category agrees on the payload. ``function_name`` is the field the
    frontend renders (``CallEventStream.tsx`` reads ``data.function_name``);
    ``arguments`` carries the parsed tool arguments alongside it.

    Args:
        call_id: Database call ID (keeps the workspace resolution above working).
        function_name: The SWAIG function the model invoked, verbatim. Never
            synthesize one: an inferred name here reads as fact in the UI.
        arguments: Parsed argument dict, when the producer has one.
        call_sid: SignalWire call SID, for room targeting + sid-keyed consumers.
        source: Producer tag ('post_prompt' / 'debug_events') so a duplicate is
            attributable when debug telemetry is switched on alongside.
    """
    data = {
        'function_name': function_name,
        'arguments': arguments if isinstance(arguments, dict) else {},
    }
    if source:
        data['source'] = source
    if epoch_time is not None:
        # The platform's clock for the invocation, also kept on the persisted
        # row: a viewer holding both copies matches them on it.
        data['epoch_time'] = epoch_time
    emit_call_event(call_id, 'ai_tool_call', data, call_sid)


# There is no 'agent_status' handler: status changes go through
# PUT /api/queues/agent/status, and a socket handler would only be a second
# way in for any signed-in socket. 'agent_status' travels one way, server to
# page (agent_presence, call_offers).


@socketio.on('reject_call_assignment')
def handle_reject_call_assignment(data):
    """Agent declined the incoming call banner. Re-queue the call so another
    agent can pick it up, and free the declining agent.

    Without this handler the call would stay ``assigned`` indefinitely:
    `assigned_agent_id` still pointing at the declining agent, no other
    agent ever gets a shot, the caller holds forever, and the Redis queue
    counter stays inflated (a lone caller hears "you are number 2 in
    queue").
    """
    token = data.get('token') or request.headers.get('Authorization', '').replace('Bearer ', '')
    call_id = data.get('call_id')
    conference_name = data.get('conference_name')

    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid token'})
        return

    logger.info(
        f"Agent {user_id} declined call assignment "
        f"(call_id={call_id}, conf={conference_name})"
    )

    if not call_id:
        emit('error', {'message': 'call_id required'})
        return

    call = None
    if str(call_id).isdigit():
        call = Call.query.filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call:
        logger.warning(f"Reject: call {call_id} not found")
        return

    # Tenancy predicate: this handler mutates call state and
    # re-queues by id/sid; without a workspace check any visitor's socket
    # could requeue another workspace's live call (unassigning its agent).
    # Workspace-bound users may only reject calls in their own workspace;
    # platform users (workspace NULL) stay unscoped.
    rejecting_user = User.find_by_id(user_id)
    if rejecting_user is None or (
        rejecting_user.workspace_id is not None
        and call.workspace_id != rejecting_user.workspace_id
    ):
        logger.warning(
            f"Reject: user {user_id} denied rejecting call {call.id} "
            f"(cross-workspace)"
        )
        emit('error', {'message': 'Not authorized for this call'})
        return

    # Pages decline over HTTP (POST /api/calls/<id>/decline); this socket
    # path remains for a page that still emits it.
    try:
        from app.services.call_offers import decline_offer
        if decline_offer(call, int(user_id)) is None:
            logger.info(f"Reject ignored for call {call.id}: nothing offered to agent {user_id}")
            emit('error', {'message': 'This assignment is no longer active'})
    except Exception as e:
        logger.error(f"Error processing reject_call_assignment: {e}")
        db.session.rollback()


@socketio.on('join_tap')
def handle_join_tap(data):
    """Authorize the requester for tap audio on a specific call.

    The tap audio stream
    (``tap_audio``/``tap_status``/``tap_metadata`` emits in
    :mod:`app.services.tap_relay`) is room-scoped to ``tap:{call_id}``.
    Sockets only see the stream after this handler validates them against
    the same permission check ``call_control.start_monitor`` uses for the
    REST monitor surface, so the "Listen" button maps to one auth model
    regardless of whether it's tap audio or conference silent-join.

    Request body: ``{token: str, call_id: str|int}``.

    Permission decision mirrors ``call_control.py:start_monitor``:
      - human-handled conference call: requires ``can_listen_human_calls``
      - everything else (AI sessions, tap-only monitoring): requires
        ``can_listen_ai_calls``

    On failure, emit a ``tap_error`` event with a reason and do not join
    the room. (Errors go to this socket only, not broadcast, so we don't
    leak that the call exists.)
    """
    token = data.get('token') or request.headers.get('Authorization', '').replace('Bearer ', '')
    raw_call_id = data.get('call_id')

    user_id = verify_token(token)
    if not user_id:
        emit('tap_error', {'message': 'Invalid token'})
        return
    if not raw_call_id:
        emit('tap_error', {'message': 'call_id required'})
        return

    # Resolve to a Call row so we can pick the right permission flag.
    from app.models.call import Call
    from app.models.user import User
    call = None
    if str(raw_call_id).isdigit():
        call = Call.query.filter_by(id=int(raw_call_id)).first()
    if not call:
        call = Call.find_by_sid(str(raw_call_id))
    if not call:
        # Don't tell the caller whether the call exists or just failed
        # auth: both look the same to them.
        emit('tap_error', {'message': 'Tap not available'})
        return

    user = User.query.filter_by(id=user_id).first()
    if not user:
        emit('tap_error', {'message': 'Invalid token'})
        return

    # Tenancy predicate: tap audio never crosses workspaces. Socket
    # handlers run unscoped, so enforce explicitly; platform users
    # (workspace NULL) monitor across by design. Same message as the
    # not-found path so probes can't distinguish.
    if user.workspace_id is not None and call.workspace_id != user.workspace_id:
        emit('tap_error', {'message': 'Tap not available'})
        return

    is_human_call = bool(call.conference_name and call.handler_type == 'human')
    required_flag = 'can_listen_human_calls' if is_human_call else 'can_listen_ai_calls'
    # Owner bypass: you may always listen to your own call (the call you
    # initiated or are assigned to). Otherwise the listen-permission flag
    # decides (supervisors/admins monitoring others' calls), the same
    # inside a workspace as in clone-and-own.
    is_owner = (call.user_id == user_id) or (call.assigned_agent_id == user_id)
    flag_grants = user.has_permission(required_flag)
    if not is_owner and not flag_grants:
        logger.warning(
            f"join_tap: user {user_id} lacks {required_flag} for call "
            f"{call.id} (human={is_human_call})"
        )
        emit('tap_error', {
            'message': 'Missing required permissions',
            'required_permissions': [required_flag],
        })
        return

    # The tap stream emits use the SignalWire call_id (string), not the
    # DB id. Join the room under that key so the producer's emits land
    # on this socket.
    room = f'tap:{call.signalwire_call_sid}'
    join_room(room)
    logger.info(f"join_tap: user {user_id} joined {room} (call DB id {call.id})")
    emit('tap_joined', {
        'call_id': call.signalwire_call_sid,
        'db_call_id': call.id,
    })


@socketio.on('leave_tap')
def handle_leave_tap(data):
    """Stop receiving tap audio for a call. Idempotent: leaving a room
    you're not in is a no-op. No auth needed; the worst a caller can do
    is leave a room they weren't authorized to be in anyway."""
    raw_call_id = data.get('call_id')
    if not raw_call_id:
        return
    # Accept either the DB id or the SignalWire sid; the producer keys
    # by sid, so resolve.
    from app.models.call import Call
    call = None
    if str(raw_call_id).isdigit():
        call = Call.query.filter_by(id=int(raw_call_id)).first()
    if not call:
        call = Call.find_by_sid(str(raw_call_id))
    sid = call.signalwire_call_sid if call else str(raw_call_id)
    leave_room(f'tap:{sid}')


def broadcast_queue_updates():
    """Push the queue wallboard to each workspace that has watchers.

    Iterates only workspaces with at least one connected socket (the
    ``ws_clients:{id}`` sets maintained by connect/disconnect), computes each
    workspace's stats from its own ``ws:{id}:queue:{slug}`` keys, and emits
    to its ``ws:{id}`` room, so no workspace sees another's depths and
    repeated slugs don't collide. In clone-and-own everything lives in the
    single default workspace, so this is one iteration with the floor-wide
    payload.
    """
    redis_client = get_redis_client()
    if not redis_client:
        logger.error("Redis not available for queue updates")
        return

    from app.models.queue import Queue
    from app.services.ws_rooms import (
        active_socket_workspace_ids, workspace_room, ws_key,
    )

    from app.models import Workspace

    active_ids = list(active_socket_workspace_ids(redis_client))
    # Public id rides along in each queue dict (the agent desktop ignores
    # it) so a platform operator watching a foreign workspace room can
    # attribute wallboard ticks. Batch the id-to-public_id map in one query
    # per tick instead of a SELECT per active workspace (this loop runs every
    # 5s from the monitor thread).
    public_ids = {}
    if active_ids:
        public_ids = {
            w.id: w.public_id
            for w in Workspace.query.filter(Workspace.id.in_(active_ids)).all()
        }

    for ws_id in active_ids:
        # Skip a workspace whose row was deleted (reaped) between the
        # ws_clients read and now: emitting workspace:null would defeat the
        # operator watch-feed's attribution filter.
        ws_public = public_ids.get(ws_id)
        if ws_public is None:
            continue
        queues_data = []
        slugs = [
            q.slug
            for q in Queue.query.filter_by(is_active=True, workspace_id=ws_id).all()
        ]
        for queue_id in slugs:
            queue_key = ws_key(ws_id, f"queue:{queue_id}")
            queue_depth = redis_client.zcard(queue_key)

            # Calculate wait times
            calls = redis_client.zrange(queue_key, 0, -1)
            wait_times = []
            now = datetime.utcnow()

            for call_json in calls:
                call_data = json.loads(call_json)
                enqueued = datetime.fromisoformat(call_data['enqueued_at'])
                wait_times.append((now - enqueued).total_seconds())

            avg_wait = sum(wait_times) / len(wait_times) if wait_times else 0
            longest_wait = max(wait_times) if wait_times else 0

            # Determine severity
            severity = 'critical' if queue_depth > 10 else 'warning' if queue_depth > 5 else 'normal'

            queues_data.append({
                'id': queue_id,
                'name': queue_id.capitalize(),
                'workspace': ws_public,
                'waiting': queue_depth,
                'avgWait': int(avg_wait),
                'longest': int(longest_wait),
                'severity': severity,
                'trend': 'stable',  # Calculate based on history
                'waitingCalls': []  # Add actual call previews if needed
            })

        socketio.emit('queue_update', queues_data, room=workspace_room(ws_id))


# Schedule periodic queue updates
_monitor_started = False

def start_queue_monitor():
    """Start the wallboard broadcaster thread (one lock-holder at a time).

    The thread always starts; the Redis lock decides which worker actually
    broadcasts each tick. Every worker runs the loop and contends for the
    lock per tick, so the broadcaster survives restarts and worker deaths
    with at most one lost interval. (A worker that tried only once at boot
    would leave no wallboard after a quick restart: a dead worker's lock
    outlives it by up to 10 s.)
    """
    global _monitor_started

    # Prevent multiple monitors in this process
    if _monitor_started:
        return

    import uuid
    from threading import Thread
    import time

    worker_token = str(uuid.uuid4())

    def _holds_or_acquires_lock(redis_client) -> bool:
        """One lock-holder across workers; we broadcast only while owning it."""
        if not redis_client:
            return True  # no Redis: single-worker dev shape, just broadcast
        try:
            if redis_client.set('queue_monitor_lock', worker_token, nx=True, ex=10):
                return True
            current = redis_client.get('queue_monitor_lock')
            current = current.decode() if isinstance(current, bytes) else current
            if current == worker_token:
                redis_client.expire('queue_monitor_lock', 10)
                return True
            return False
        except Exception as e:
            logger.warning(f"Queue monitor lock check failed: {e}")
            return True  # Redis blip: duplicate broadcasts beat none

    def monitor_queues():
        # Import Flask app for context in background thread
        from app import create_app_context
        while True:
            try:
                if _holds_or_acquires_lock(get_redis_client()):
                    # broadcast_queue_updates uses SQLAlchemy models (Queue),
                    # so it needs the Flask app context in this background thread
                    with create_app_context():
                        broadcast_queue_updates()
            except Exception as e:
                logger.error(f"Error broadcasting queue updates: {e}")
            time.sleep(5)  # Update every 5 seconds

    thread = Thread(target=monitor_queues, daemon=True)
    thread.start()
    _monitor_started = True
    logger.info("Queue monitor started")


# Don't start automatically on import - let the app context handle it
