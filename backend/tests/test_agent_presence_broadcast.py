"""An agent's disconnect reaches the other screens, and their browser
coming back brings them back.

When an agent's last socket goes they are demoted to 'offline', and every
other client (supervisor wallboard, agent lists, dashboard) has to hear it,
or a crashed or closed-tab agent keeps showing as Available on the screens
a supervisor routes from. The announcement comes from the status write
itself (every change, by anyone: app/services/agent_presence.announce,
tested in test_agent_presence), scoped to the agent's own workspace room:
a visitor's presence is nobody else's wallboard data.

The last tab going starts a grace (agent_presence.tab_closed), so a network
blip doesn't demote a busy agent. An agent demoted only for having no
browser is restored when one comes back; a status they chose is never
touched.
"""
from datetime import datetime

import pytest
from flask import Flask

from app import db, socketio
from app.models import User, Workspace
from app.services import agent_sockets, socketio_events
from app.services.ws_rooms import workspace_room


@pytest.fixture()
def app():
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
    )
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def emitted(monkeypatch):
    """Capture every socketio.emit as (event, payload, room)."""
    events = []

    def _emit(event, payload=None, **kwargs):
        events.append((event, payload, kwargs.get('room')))

    monkeypatch.setattr(socketio, 'emit', _emit)
    return events


@pytest.fixture()
def tasks(monkeypatch):
    """Background tasks (the disconnect grace) are recorded, run by hand;
    their sleeps move agent_presence's clock on."""
    from types import SimpleNamespace
    from app.services import agent_presence
    started, now = [], [1_000_000.0]
    monkeypatch.setattr(agent_presence, 'time', SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(socketio, 'start_background_task', lambda fn, *a: started.append((fn, a)))
    monkeypatch.setattr(socketio, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
    return started


@pytest.fixture(autouse=True)
def _no_held_tabs(monkeypatch):
    """The connections 'this process' holds start empty in every test."""
    monkeypatch.setattr(agent_sockets, '_held', {})
    monkeypatch.setattr(agent_sockets, '_held_sets', {})


def _agent():
    stamp = datetime.utcnow().timestamp()
    workspace = Workspace(name=f'ws-{stamp}')
    db.session.add(workspace)
    db.session.flush()
    user = User(email=f'agent-{stamp}@test.local', workspace_id=workspace.id)
    user.set_password('x')
    db.session.add(user)
    db.session.commit()
    return user


class FakeRedis:
    """What the disconnect sweep and the tab bookkeeping touch."""

    def __init__(self, client_sets=None):
        self.sets = {k: set(v) for k, v in (client_sets or {}).items()}
        self.kv = {}

    def scan_iter(self, pattern):
        prefix, _, suffix = pattern.partition('*')
        for key in list(self.sets):
            if key.startswith(prefix) and key.endswith(suffix):
                yield key

    def sadd(self, key, *members):
        self.sets.setdefault(key, set()).update(members)

    def srem(self, key, member):
        bucket = self.sets.get(key)
        if bucket and member in bucket:
            bucket.discard(member)
            return 1
        return 0

    def smembers(self, key):
        return set(self.sets.get(key, ()))

    def scard(self, key):
        return len(self.sets.get(key, ()))

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, **_kwargs):
        self.kv[key] = value
        return True

    def delete(self, *keys):
        for key in keys:
            self.kv.pop(key, None)

    def exists(self, key):
        return 1 if key in self.kv else 0


class FakeQueueService:
    """Stands in for QueueService, which the handlers import inline."""

    instances = []

    def __init__(self, redis_client, workspace_id=None):
        self.statuses = FakeQueueService.statuses
        self.redis = redis_client
        FakeQueueService.instances.append(self)

    def get_agent_status(self, agent_id):
        return self.statuses.get(str(agent_id))

    def set_agent_status(self, agent_id, status, current_call_id=None, reason=None):
        self.statuses[str(agent_id)] = {'status': status}
        # As the real one does: every change is announced.
        from app.services.agent_presence import announce
        announce(agent_id, status, reason)


@pytest.fixture()
def queue_service(monkeypatch):
    FakeQueueService.statuses = {}
    FakeQueueService.instances = []
    monkeypatch.setattr(
        'app.services.queue_service.QueueService', FakeQueueService)
    return FakeQueueService


def _use_redis(monkeypatch, redis_client):
    monkeypatch.setattr(
        'app.services.redis_service.get_redis_client', lambda: redis_client)
    agent_sockets.beat(redis_client)  # this process holds the tabs below


def _as_socket(monkeypatch, sid):
    """Handlers read request.sid; the module imported `request` by name."""
    class _Req:
        pass
    req = _Req()
    req.sid = sid
    monkeypatch.setattr(socketio_events, 'request', req)
    return req


def _tabs(redis_client, agent, *sids):
    """Tabs of ``agent`` connected to this process (Redis is the patched
    client)."""
    for sid in sids:
        agent_sockets.connected(sid, agent.id)


def _run(tasks):
    while tasks:
        fn, args = tasks.pop(0)
        fn(*args)


def _reconnect(monkeypatch, agent, sid):
    _as_socket(monkeypatch, sid)
    monkeypatch.setattr(socketio_events, 'verify_token', lambda _t: agent.id)
    monkeypatch.setattr(socketio_events, 'join_room', lambda *_a, **_k: None)
    monkeypatch.setattr(socketio_events, 'emit', lambda *_a, **_k: None)
    socketio_events.handle_authenticate({'token': 't'})


# ------------------------------------------------------------ on disconnect

def test_losing_the_last_socket_announces_offline_after_the_grace(
    app, emitted, monkeypatch, queue_service, tasks,
):
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'available'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1')
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()
    assert queue_service.statuses[str(agent.id)]['status'] == 'available'  # not yet
    _run(tasks)

    assert queue_service.statuses[str(agent.id)]['status'] == 'offline'
    assert ('agent_online_status',
            {'agent_id': agent.id, 'status': 'offline'},
            workspace_room(agent.workspace_id)) in emitted


def test_a_tab_back_within_the_grace_keeps_the_agent_present(
    app, emitted, monkeypatch, queue_service, tasks,
):
    """A reload or a blip: the last tab goes, a new one is back in seconds."""
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'busy'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1')
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()
    _tabs(redis, agent, 'sid-2')
    _run(tasks)

    assert queue_service.statuses[str(agent.id)]['status'] == 'busy'
    assert emitted == []


def test_a_second_open_tab_keeps_the_agent_present(app, emitted, monkeypatch, queue_service, tasks):
    """Only the last socket going means the agent left."""
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'available'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1', 'sid-2')
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()

    assert tasks == []
    assert queue_service.statuses[str(agent.id)]['status'] == 'available'
    assert emitted == []


def test_a_tab_held_by_a_process_that_stopped_is_not_a_tab(
    app, emitted, monkeypatch, queue_service, tasks,
):
    """A server restart closes connections without a disconnect. An id whose
    process has stopped is not a tab, or the agent would never look gone."""
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'available'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1')
    redis.set('socket_owner:ghost', 'a-process-that-stopped')
    redis.sadd(f'user:{agent.id}:clients', 'ghost', 'no-owner-recorded')
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()
    _run(tasks)

    assert queue_service.statuses[str(agent.id)]['status'] == 'offline'
    assert redis.smembers(f'user:{agent.id}:clients') == set()


def test_a_disconnect_searches_nothing_and_leaves_the_workspace_set(
    app, monkeypatch, queue_service, tasks,
):
    """The process that held the connection knows whose it was and which
    sets list it, so a disconnect needs no scan of the keyspace."""
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'available'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _reconnect(monkeypatch, agent, 'sid-1')
    assert redis.smembers(f'ws_clients:{agent.workspace_id}') == {'sid-1'}
    monkeypatch.setattr(redis, 'scan_iter', lambda *_a, **_k: pytest.fail('searched Redis'))

    socketio_events.handle_disconnect()

    assert redis.smembers(f'ws_clients:{agent.workspace_id}') == set()
    assert redis.smembers(f'user:{agent.id}:clients') == set()
    assert [fn.__name__ for fn, _ in tasks] == ['_after_disconnect']


@pytest.mark.parametrize('deliberate', ['break', 'offline'])
def test_a_deliberate_status_is_not_demoted_or_announced(
    app, emitted, monkeypatch, queue_service, tasks, deliberate,
):
    """'break' is a choice the agent made; a disconnect must not overwrite it
    and must not tell the workspace something changed when nothing did."""
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': deliberate}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1')
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()
    _run(tasks)

    assert queue_service.statuses[str(agent.id)]['status'] == deliberate
    assert emitted == []


# ------------------------------------------------------- the round trip

def test_an_agent_demoted_for_no_browser_is_back_when_a_tab_is(
    app, emitted, monkeypatch, queue_service, tasks,
):
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': 'available'}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)
    _tabs(redis, agent, 'sid-1')
    _as_socket(monkeypatch, 'sid-1')
    socketio_events.handle_disconnect()
    _run(tasks)
    assert queue_service.statuses[str(agent.id)]['status'] == 'offline'
    emitted.clear()

    _reconnect(monkeypatch, agent, 'sid-2')

    assert queue_service.statuses[str(agent.id)]['status'] == 'available'
    assert ('agent_online_status', {'agent_id': agent.id, 'status': 'available'},
            workspace_room(agent.workspace_id)) in emitted


@pytest.mark.parametrize('deliberate', ['break', 'offline'])
def test_a_reconnect_does_not_undo_a_status_the_agent_chose(
    app, emitted, monkeypatch, queue_service, tasks, deliberate,
):
    agent = _agent()
    queue_service.statuses[str(agent.id)] = {'status': deliberate}
    redis = FakeRedis()
    _use_redis(monkeypatch, redis)

    _reconnect(monkeypatch, agent, 'sid-2')

    assert queue_service.statuses[str(agent.id)]['status'] == deliberate
    assert emitted == []


def test_a_disconnect_with_redis_unavailable_still_stops_holding_the_tab(app, monkeypatch, queue_service):
    """The handler forgets the socket even without Redis, or the process's
    heartbeat would go on recording a closed tab for good."""
    monkeypatch.setattr('app.services.redis_service.get_redis_client', lambda: None)
    monkeypatch.setattr(agent_sockets, '_held', {'sid-1': '5'})
    _as_socket(monkeypatch, 'sid-1')

    socketio_events.handle_disconnect()

    assert agent_sockets._held == {}
