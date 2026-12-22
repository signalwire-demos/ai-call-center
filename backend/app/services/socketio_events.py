from flask_socketio import emit, join_room, leave_room
from flask import request
from app import socketio
from app.models import Call, User
from app.models.user import SUPERVISORY_ROLES
from app.utils.jwt_utils import verify_token
from app.services import agent_sockets
from app.services.ws_rooms import workspace_room, ws_clients_key
import logging

logger = logging.getLogger(__name__)


def _join_workspace_room(user_id) -> None:
    """Join the authenticated socket to its workspace room.

    Workspace-scoped emits (queue_update, call_update, call_ended,
    wallboard, config changes, …) all target ``ws:{workspace_id}``; this
    server-side join is what makes them reach the user's page, with no
    client-side join protocol. Platform users
    (workspace NULL: every clone-and-own user, plus the hosted operator)
    land in the default workspace's room, which in clone-and-own is the
    whole floor. Also records the sid in ``ws_clients:{id}`` so the
    wallboard knows which workspaces have watchers.
    """
    try:
        user = User.find_by_id(user_id)
        ws_id = user.workspace_id if user else None
        join_room(workspace_room(ws_id))
        agent_sockets.in_set(request.sid, ws_clients_key(ws_id))
    except Exception as e:
        # A failed workspace join degrades realtime (no dashboard pushes)
        # but must not kill the connection handshake.
        logger.warning(f"workspace room join failed for user {user_id}: {e}")


def _note_tab(user_id) -> None:
    """Record this socket as one of the user's open tabs (agent_sockets), and
    give back the status of an agent taken Offline only because no browser
    was open (agent_presence.browser_back). Best-effort: it must not kill
    the connection handshake."""
    try:
        from app.services import agent_presence, agent_sockets
        agent_sockets.connected(request.sid, user_id)
        agent_presence.browser_back(user_id)
    except Exception as e:
        logger.warning(f"tab bookkeeping failed for user {user_id}: {e}")


@socketio.on('connect')
def handle_connect(auth=None):
    """Handle client connection.

    Auto-authenticates using the token from connection auth if provided.
    This ensures the user joins their room even if the separate 'authenticate' event fails.
    """
    client_id = request.sid
    logger.info(f"Socket connected: {client_id} (auth_provided={bool(auth)})")

    # Try to auto-authenticate from connection auth
    token = None
    if auth and isinstance(auth, dict):
        token = auth.get('token')

    if token:
        user_id = verify_token(token)
        if user_id:
            # Join user's room automatically
            join_room(str(user_id))
            _note_tab(user_id)
            _join_workspace_room(user_id)
            logger.info(f"Socket auto-auth: {client_id} -> user {user_id} (joined room '{user_id}')")
            emit('authenticated', {
                'message': 'Authentication successful',
                'user_id': user_id
            })
        else:
            logger.warning(f"Socket {client_id}: invalid token on connect")
            # The page refreshes its token and authenticates again on this.
            emit('error', {'message': 'Invalid or expired token', 'code': 'auth_failed'})
    else:
        logger.debug(f"Socket {client_id}: no auth token on connect")

    emit('connected', {'message': 'Connected to SignalWire Transcription Service'})


@socketio.on('disconnect')
def handle_disconnect():
    """A tab closed. Its connection comes off the record, and if it was the
    agent's last tab they leave routing after a grace unless one is back by
    then (a reload or a network blip reconnects within seconds:
    agent_presence.tab_closed). This process held the connection, so it
    knows whose it was and which sets list it (agent_sockets.forget):
    nothing is searched for. Best-effort: a failure is logged, not raised.
    """
    client_id = request.sid
    logger.info(f"Client disconnected: {client_id}")
    try:
        owner = agent_sockets.forget(client_id)
    except Exception as e:
        logger.warning(f"Disconnect cleanup: could not forget socket {client_id}: {e}")
        return
    if owner is None:
        return
    try:
        from app.services.agent_presence import tab_closed
        tab_closed(owner)
    except Exception as e:
        logger.warning(f"Disconnect cleanup: presence check for user {owner} failed (non-fatal): {e}")


@socketio.on('authenticate')
def handle_authenticate(data):
    """Authenticate WebSocket connection."""
    token = data.get('token')
    if not token:
        emit('error', {'message': 'No token provided'})
        return False

    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid or expired token', 'code': 'auth_failed'})
        return False

    # Join user's room (a string, to match the emit room format)
    join_room(str(user_id))
    # An agent taken Offline only because no browser was open is restored
    # here; a status they chose (Break, Offline) is left alone.
    _note_tab(user_id)
    _join_workspace_room(user_id)

    emit('authenticated', {
        'message': 'Authentication successful',
        'user_id': user_id
    })

    logger.info(f"Client authenticated: {request.sid} -> User: {user_id}, joined room '{str(user_id)}'")
    return True


def _platform_user_from(data):
    """Resolve the requesting platform user for the watch handlers, or None.

    Workspace-bound sockets get exactly their own workspace room: a
    visitor must never be able to watch another workspace, so anything
    with a workspace_id is refused here, not just unauthenticated sockets.
    """
    token = (data or {}).get('token') or \
        request.headers.get('Authorization', '').replace('Bearer ', '')
    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid or expired token'})
        return None
    user = User.find_by_id(user_id)
    if user is None or user.workspace_id is not None:
        emit('error', {'message': 'Not available'})
        return None
    return user


def _watched_workspace(data):
    """Resolve the watch target Workspace row by public id, or None.

    The template workspace is refused: it is the platform user's home room
    (joined at connect), so watch would be a no-op and unwatch would cut
    their own default event stream.
    """
    from app.models import Workspace
    from app.tenancy import DEFAULT_WORKSPACE_ID
    public_id = str((data or {}).get('workspace_id') or '').strip()
    ws = Workspace.query.filter_by(public_id=public_id).first() if public_id else None
    if ws is None or ws.id == DEFAULT_WORKSPACE_ID:
        emit('error', {'message': 'Workspace not found'})
        return None
    return ws


@socketio.on('watch_workspace')
def handle_watch_workspace(data):
    """Platform operator drills into one workspace's realtime stream.

    Operator view: joins this socket to ``ws:{id}`` so every
    workspace-scoped emit (queue updates, call lifecycle, config changes,
    verification) reaches the operator live. The sid also lands in
    ``ws_clients:{id}`` so the 5s wallboard treats the workspace as
    watched; the disconnect takes it out again (agent_sockets.forget).
    """
    user = _platform_user_from(data)
    if user is None:
        return
    ws = _watched_workspace(data)
    if ws is None:
        return
    join_room(workspace_room(ws.id))
    agent_sockets.in_set(request.sid, ws_clients_key(ws.id))
    logger.info("watch_workspace: operator %s watching ws %s", user.id, ws.public_id)
    emit('watching_workspace', {'workspace_id': ws.public_id})


@socketio.on('unwatch_workspace')
def handle_unwatch_workspace(data):
    """Leave a watched workspace's realtime stream (operator view)."""
    user = _platform_user_from(data)
    if user is None:
        return
    ws = _watched_workspace(data)
    if ws is None:
        return
    leave_room(workspace_room(ws.id))
    agent_sockets.out_of_set(request.sid, ws_clients_key(ws.id))
    logger.info("watch_workspace: operator %s stopped watching ws %s", user.id, ws.public_id)
    emit('unwatched_workspace', {'workspace_id': ws.public_id})


@socketio.on('join_call')
def handle_join_call(data):
    """Join a call room to receive real-time updates.

    The call room carries the live transcript, AI context, KB facts and
    coaching for the call, so a valid token is not enough: the requester
    must own the call (initiated / assigned) or hold a listen permission
    (supervisor/admin), mirroring join_tap's authorization. Otherwise
    anyone signed in could join another user's room (call sids can be
    listed) and passively receive their conversation.
    """
    call_sid = data.get('call_sid')
    token = data.get('token')

    if not call_sid or not token:
        emit('error', {'message': 'Missing call_sid or token'})
        return

    # Verify user has access to this call
    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid or expired token'})
        return

    user = User.find_by_id(user_id)
    if not user:
        emit('error', {'message': 'Invalid or expired token'})
        return

    # Resolve the call (accept DB id or SignalWire call_id) and authorize.
    call = None
    if str(call_sid).isdigit():
        call = Call.query.filter_by(id=int(call_sid)).first()
    if not call:
        call = Call.find_by_sid(str(call_sid))
    if not call:
        # Don't disclose whether the room exists vs. auth failed.
        emit('error', {'message': 'Call not available'})
        return

    # Tenancy predicate (safety comes from scope, not flags): a
    # workspace-bound user may only enter rooms for calls in their own
    # workspace. Socket handlers run with no g.workspace_id, so the ORM
    # auto-filter doesn't apply here; enforce explicitly. Platform users
    # (workspace NULL) see across workspaces by design. Same message as
    # the not-found path so cross-tenant probes can't distinguish
    # "exists elsewhere" from "doesn't exist".
    if user.workspace_id is not None and call.workspace_id != user.workspace_id:
        emit('error', {'message': 'Call not available'})
        return

    role = user.role or ''
    is_owner = (call.user_id == user.id) or (call.assigned_agent_id == user.id)
    is_privileged = role in SUPERVISORY_ROLES
    is_human_call = bool(call.conference_name and call.handler_type == 'human')
    listen_flag = 'can_listen_human_calls' if is_human_call else 'can_listen_ai_calls'
    # A hosted visitor holds a supervisory role over their own workspace,
    # so within the workspace plain flag/role semantics apply, identical to
    # clone-and-own.
    flag_grants = user.has_permission(listen_flag)
    authorized = is_owner or is_privileged or flag_grants

    if not authorized:
        logger.warning(
            f"join_call: user {user_id} denied room for call {call.id} "
            f"(owner={is_owner}, role={role})"
        )
        emit('error', {'message': 'Not authorized for this call'})
        return

    # Join the call room. Producers key emits by SignalWire call_id, so
    # join under that (falling back to the supplied identifier).
    room = call.signalwire_call_sid or str(call_sid)
    join_room(room)

    emit('joined_call', {
        'message': f'Joined call room: {room}',
        'call_sid': room
    })

    logger.info(f"Client {request.sid} joined call room: {room} (call DB id {call.id})")


@socketio.on('leave_call')
def handle_leave_call(data):
    """Leave a call room."""
    call_sid = data.get('call_sid')

    if not call_sid:
        emit('error', {'message': 'Missing call_sid'})
        return

    # Leave the call room
    leave_room(call_sid)

    emit('left_call', {
        'message': f'Left call room: {call_sid}',
        'call_sid': call_sid
    })

    logger.info(f"Client {request.sid} left call room: {call_sid}")


@socketio.on('ping')
def handle_ping():
    """Handle ping to keep connection alive."""
    emit('pong', {'timestamp': request.sid})


# Conference socket handlers
@socketio.on('join_conference')
def handle_join_conference(data):
    """Join a conference room to receive real-time updates."""
    conference_name = data.get('conference_name')
    token = data.get('token')

    if not conference_name or not token:
        emit('error', {'message': 'Missing conference_name or token'})
        return

    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid or expired token'})
        return

    # Tenancy predicate: token validity alone would let any authenticated
    # socket join any conference room by name (names are derivable:
    # interaction-<call_sid>). A workspace-bound user may only enter rooms
    # for conferences whose call is in their own workspace; an unresolvable
    # conference/call fails closed for them. Platform users (workspace
    # NULL: clone-and-own users and the hosted operator) are not checked.
    # Same error message as any other failure so probes can't distinguish.
    user = User.find_by_id(user_id)
    if not user:
        emit('error', {'message': 'Invalid or expired token'})
        return
    if user.workspace_id is not None:
        from app.models import Conference
        # Any status: whose conference it is doesn't change when it ends, and
        # a returned or transferred caller's reopens only once the next
        # agent's line is in, which can be after their page asks for the room.
        conference = Conference.get_by_name(conference_name)
        conf_call = Call.find_by_sid(conference.call_id) if conference else None
        if conf_call is None or conf_call.workspace_id != user.workspace_id:
            logger.warning(
                f"join_conference: user {user_id} denied room for "
                f"conference {conference_name} (cross-workspace or unresolvable)"
            )
            emit('error', {'message': 'Conference not available'})
            return

    # Join the conference room
    room_name = f'conference:{conference_name}'
    join_room(room_name)

    # Who is on the call already. The page lists the people its room's join
    # and leave events name, so without this whoever joined before it (the
    # caller and the agent, for a backup or supervisor joining a live call)
    # would never be listed. Read after join_room: a join or leave this
    # read misses is announced to the room after it.
    participants = []
    try:
        from app.models import Conference
        conference = Conference.get_by_name(conference_name)
        if conference is not None:
            participants = [p.to_dict() for p in conference.participants.filter_by(status='active')]
    except Exception as e:
        logger.warning(f"join_conference: could not list who is in {conference_name}: {e}")

    emit('joined_conference', {
        'message': f'Joined conference room: {conference_name}',
        'conference_name': conference_name,
        'participants': participants,
    })

    # A page re-joining after its socket dropped missed whatever was said to
    # the room meanwhile. If the call ended then (the caller hung up), it
    # never heard call_ended, and without this its agent's line would stay
    # alone in the empty conference while the page went on showing the
    # call. Said again, to it.
    try:
        from app.models import Conference
        conference = Conference.get_by_name(conference_name)
        ended_call = Call.find_by_sid(conference.call_id) if conference and conference.call_id else None
        if ended_call is not None and (ended_call.ended_at is not None
                                       or ended_call.status in Call.TERMINAL_STATUSES):
            emit('call_ended', {
                'callId': ended_call.id,
                'call_sid': ended_call.signalwire_call_sid,
                'conference_name': conference_name,
                'reset_ui': True,
            })
    except Exception as e:
        logger.warning(f"join_conference: could not check whether {conference_name}'s call ended: {e}")

    logger.info(f"Client {request.sid} joined conference room: {room_name}")


@socketio.on('leave_conference')
def handle_leave_conference(data):
    """Leave a conference room."""
    conference_name = data.get('conference_name')

    if not conference_name:
        emit('error', {'message': 'Missing conference_name'})
        return

    room_name = f'conference:{conference_name}'
    leave_room(room_name)

    emit('left_conference', {
        'message': f'Left conference room: {conference_name}',
        'conference_name': conference_name
    })

    logger.info(f"Client {request.sid} left conference room: {room_name}")


@socketio.on('agent_answered')
def handle_agent_answered(data):
    """Handle agent answering a server-initiated call.

    When an agent answers a call from the backend, they need to be joined
    to the interaction conference via REST API. This is needed because
    Call Fabric subscribers don't support SWML url callbacks like phone calls do.
    """
    logger.info(f"agent_answered received: {data}")

    call_id = data.get('call_id')
    conference_name = data.get('conference_name')
    agent_id = data.get('agent_id')
    token = data.get('token')

    if not all([call_id, conference_name, token]):
        logger.warning("agent_answered: missing call_id, conference_name, or token")
        emit('error', {'message': 'Missing call_id, conference_name, or token'})
        return

    user_id = verify_token(token)
    if not user_id:
        emit('error', {'message': 'Invalid or expired token'})
        return

    # This bridges a client-supplied leg
    # (call_id) into a client-supplied conference. Without a check, a caller
    # could bridge an arbitrary leg into any conference (conference_name is
    # derivable). Verify the conference belongs to a call this user is the
    # assigned agent / owner of (or the user is supervisor/admin).
    user = User.find_by_id(user_id)
    if not user:
        emit('error', {'message': 'Invalid or expired token'})
        return
    from app.models import Conference
    conference = Conference.get_active_by_name(conference_name)
    conf_call = Call.find_by_sid(conference.call_id) if conference else None
    # Tenancy predicate: every hosted visitor is 'admin' of
    # their own workspace, so the role check below does not bound this
    # handler: without a workspace gate a visitor could bridge a leg into
    # another workspace's live conference. Workspace-bound users must
    # resolve the conference to a call in their workspace; platform users
    # (workspace NULL) stay unscoped.
    if user.workspace_id is not None and (
        conf_call is None or conf_call.workspace_id != user.workspace_id
    ):
        logger.warning(
            f"agent_answered: user {user_id} denied cross-workspace bridge "
            f"into conference {conference_name}"
        )
        emit('error', {'message': 'Not authorized for this conference'})
        return
    role = user.role or ''
    authorized = role in SUPERVISORY_ROLES or (
        conf_call is not None
        and (conf_call.assigned_agent_id == user.id or conf_call.user_id == user.id)
    )
    if not authorized:
        logger.warning(
            f"agent_answered: user {user_id} denied bridging leg {call_id} "
            f"into conference {conference_name}"
        )
        emit('error', {'message': 'Not authorized for this conference'})
        return

    try:
        from app.services.signalwire_api import SignalWireAPI
        sw_api = SignalWireAPI()

        logger.info(f"agent_answered: joining call {call_id} to conference {conference_name}")

        # Join the agent's call to the conference
        result = sw_api.add_participant_to_conference(conference_name, call_id)

        logger.info(f"agent_answered: joined conference: {result}")

        emit('agent_joined_conference', {
            'conference_name': conference_name,
            'call_id': call_id,
            'success': True
        })

    except Exception as e:
        logger.exception(f"agent_answered: failed to join call {call_id} to conference {conference_name}: {e}")
        emit('error', {'message': 'Failed to join conference'})