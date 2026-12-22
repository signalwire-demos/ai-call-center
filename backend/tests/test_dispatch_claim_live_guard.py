"""Dispatch may only claim a call that is still live.

Both atomic dispatch claims (``QueueService._push_dispatch_waiting_call``
and the immediate-dispatch path in ``queue_dispatch``) check that the call
is not terminal as well as ``assigned_agent_id IS NULL``. Without it a call
that has already ended gets ``status='assigned'`` stamped over its terminal
status, and an agent is rung for a caller who hung up. The window is real
because dispatch is triggered by an agent becoming available, which is
exactly when a queued caller may have just given up.

The guard is defined once (``live_call_claim_guard``) rather than pasted into
both statements, so the two can't drift apart.

These tests compose the fragment into the same UPDATE the production paths
run, so a change to TERMINAL_STATUSES or to the fragment is caught here. The
last two run the claim at each production site (push-dispatch, immediate
dispatch and Take), so a site that leaves the guard out or wires it in wrong
is caught too.
"""
from datetime import datetime

import pytest
from flask import Flask
from sqlalchemy import text

from app import db
from app.models import Call, User, Workspace
from app.models.call import live_call_claim_guard

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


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


def _make_call(**overrides):
    stamp = datetime.utcnow().timestamp()
    workspace = Workspace(name=f'ws-{stamp}')
    db.session.add(workspace)
    db.session.flush()
    user = User(email=f'agent-{stamp}@test.local', workspace_id=workspace.id)
    user.set_password('irrelevant')
    db.session.add(user)
    db.session.flush()
    fields = dict(
        signalwire_call_sid=f'call-{stamp}',
        user_id=user.id,
        workspace_id=workspace.id,
        destination='+15550001111',
        destination_type='phone',
        direction='inbound',
        handler_type='ai',
        status='waiting',
    )
    fields.update(overrides)
    call = Call(**fields)
    db.session.add(call)
    db.session.flush()
    return call, user


def _attempt_claim(call, agent):
    """Run the production claim statement and report whether it won."""
    guard_sql, guard_binds = live_call_claim_guard()
    result = db.session.execute(
        text(
            "UPDATE calls "
            "SET assigned_agent_id = :uid, assigned_at = :ts, status = 'assigned' "
            "WHERE id = :id AND assigned_agent_id IS NULL "
            + guard_sql +
            "RETURNING id"
        ),
        {'uid': agent.id, 'ts': datetime.utcnow(), 'id': call.id, **guard_binds},
    )
    return result.fetchone() is not None


# --------------------------------------------------------------- the guard

def test_guard_binds_every_terminal_status():
    """The fragment is generated from the constant, so the two cannot drift."""
    fragment, binds = live_call_claim_guard()
    assert set(binds.values()) == set(Call.TERMINAL_STATUSES)
    assert 'ended_at IS NULL' in fragment
    for key in binds:
        assert f':{key}' in fragment


def test_guard_prefix_is_configurable_for_statements_that_need_two():
    fragment, binds = live_call_claim_guard(prefix='x')
    assert all(k.startswith('x') for k in binds)
    assert ':x0' in fragment


# ---------------------------------------------------------------- the claim

def test_a_waiting_call_is_still_claimable(app):
    """Control: the guard must not break ordinary dispatch."""
    call, agent = _make_call()
    assert _attempt_claim(call, agent) is True
    db.session.refresh(call)
    assert call.assigned_agent_id == agent.id
    assert call.status == 'assigned'


@pytest.mark.parametrize('terminal_status', Call.TERMINAL_STATUSES)
def test_a_call_in_a_terminal_status_is_never_claimed(app, terminal_status):
    call, agent = _make_call(status=terminal_status)
    assert _attempt_claim(call, agent) is False
    db.session.refresh(call)
    assert call.assigned_agent_id is None
    assert call.status == terminal_status


def test_a_call_with_ended_at_is_never_claimed_even_mid_status(app):
    """ended_at is stamped before the status settles in some teardown paths,
    so the timestamp is checked independently of the status string."""
    call, agent = _make_call(status='waiting', ended_at=datetime.utcnow())
    assert _attempt_claim(call, agent) is False
    db.session.refresh(call)
    assert call.assigned_agent_id is None


def test_a_caller_being_released_is_never_claimed(app):
    """The hold cap claims the call for its release (end_reason) before the line
    drops; dispatch or a Take in that window connected the caller, then the
    teardown hung them up."""
    call, agent = _make_call(status='waiting', end_reason='callback_scheduled')
    assert _attempt_claim(call, agent) is False
    db.session.refresh(call)
    assert call.assigned_agent_id is None


def test_an_already_assigned_call_is_not_stolen(app):
    """The pre-existing half of the predicate still holds."""
    call, agent = _make_call()
    assert _attempt_claim(call, agent) is True
    second = User(email='other@test.local', workspace_id=call.workspace_id)
    second.set_password('irrelevant')
    db.session.add(second)
    db.session.flush()
    assert _attempt_claim(call, second) is False
    db.session.refresh(call)
    assert call.assigned_agent_id == agent.id


# ------------------------------------------------- the production statements
#
# The semantic tests above compose the fragment themselves, so they would
# still pass if a call site wired it in wrongly: a site that leaves it out
# claims ended calls again, and `+ _guard_sql + + _guard_sql` parses fine and
# raises TypeError only when the claim actually runs. So each site's own
# claim is run here: once on a call that has ended, once on a live one.

@pytest.fixture()
def queue_redis(app, monkeypatch):
    """The Redis double the dispatch paths read, with the socket emits and
    the agent's ring silenced."""
    from app import socketio
    from app.services import queue_dispatch, redis_service
    from test_queue_delegation import FakeRedis
    client = FakeRedis()
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: client)
    monkeypatch.setattr(socketio, 'emit', lambda *a, **kw: None)
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent', lambda **kw: None)
    return client


def _queued_call_and_free_agent(redis, **fields):
    """A waiting call in a workspace whose queue has an available agent."""
    from test_queue_delegation import seed_agent, seed_queue
    call, _owner = _make_call(**fields)
    workspace = db.session.get(Workspace, call.workspace_id)
    seed_queue(workspace)
    return call, seed_agent(workspace, redis, 'ed', ['en-US'])


def _after(call):
    db.session.expire_all()
    return db.session.get(Call, call.id)


def _claimed_by_push_dispatch(request, **fields):
    """QueueService._claim_waiting_call: an agent who has just become
    available claims a queued caller."""
    from app.services.queue_service import QueueService
    redis = request.getfixturevalue('queue_redis')
    call, agent = _queued_call_and_free_agent(redis, **fields)
    QueueService(redis, workspace_id=call.workspace_id)._claim_waiting_call(
        str(agent.id), agent, call, call.signalwire_call_sid)
    return _after(call), agent.id


def _claimed_by_immediate_dispatch(request, **fields):
    """queue_dispatch.enqueue_and_build_swml: a caller reaches the queue
    while an agent is free."""
    from app.services import queue_dispatch
    from test_queue_delegation import QUEUE_SLUG
    redis = request.getfixturevalue('queue_redis')
    call, agent = _queued_call_and_free_agent(redis, **fields)
    queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url='http://backend.test',
        caller_language='en-US', start_live_transcribe=False)
    return _after(call), agent.id


def _claimed_by_take(request, **fields):
    """calls.take_queued_call: an agent presses Take on a waiting caller."""
    env = request.getfixturevalue('xfer_app')
    call = Call(workspace_id=env.call.workspace_id, user_id=env.sam.id,
                signalwire_call_sid='waiting-leg-1', destination='+15555550300',
                destination_type='phone', direction='inbound', handler_type='human',
                status='waiting', queue_id='support', **fields)
    db.session.add(call)
    db.session.commit()
    env.client.post(f'/api/calls/{call.id}/take', headers=env.as_user(env.kim))
    return _after(call), env.kim.id


CLAIM_SITES = (
    pytest.param(_claimed_by_push_dispatch, id='push-dispatch'),
    pytest.param(_claimed_by_immediate_dispatch, id='immediate-dispatch'),
    pytest.param(_claimed_by_take, id='take'),
)


@pytest.mark.parametrize('claim', CLAIM_SITES)
def test_each_claim_site_applies_the_guard_exactly_once(request, claim):
    """A missing guard lets dispatch claim ended calls again; a doubled one
    raises when the claim runs, which the next test catches. Here each site
    meets a call that has ended but whose status still reads waiting, so the
    site's own status checks pass it through and only the guard in the claim
    can refuse it."""
    call, _agent_id = claim(request, ended_at=datetime.utcnow())
    assert call.assigned_agent_id is None
    assert call.status == 'waiting'


@pytest.mark.parametrize('claim', CLAIM_SITES)
def test_no_claim_site_concatenates_two_fragments_in_a_row(request, claim):
    """The exact malformation that shipped past the semantic tests:
    ``+ _guard_sql + + _guard_sql`` parses, and raises TypeError only once
    the claim runs. Each site's claim on a live call has to go through."""
    call, agent_id = claim(request)
    assert call.assigned_agent_id == agent_id
    assert call.status == 'assigned'

