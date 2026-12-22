"""Who may change an agent's status (app/services/agent_presence).

The busy a page reports when its call connects keeps the call's id on the
reservation, so the call's end knows whom to free, even after a reload. A
second tab can't put the agent back in the pool mid-offer, a reloaded page
that is idle while the server says busy doesn't go to wrap-up, and an offer
one tab answered can't be answered again from another.
"""
import json

import pytest

from app import db
from app.models import Call
from app.services import agent_presence
from app.services.ws_rooms import workspace_room

from test_call_offers import offer_app, _offer  # noqa: F401  (fixture)
from test_caller_presence import webhook_auth  # noqa: F401  (fixture)


SID = 'caller-leg-1'


def _state(env, user):
    return json.loads(env.redis.get(f'agent:{user.id}') or '{}')


def _talking(env):
    env.call.status = 'active'
    db.session.commit()


def _ended(env):
    from datetime import datetime
    env.call.status = 'ended'
    env.call.ended_at = datetime.utcnow()
    db.session.commit()


def _reap(env):
    from app.services.call_watchdog import reap_call
    reap_call(Call.query.get(env.call.id))
    db.session.expire_all()


def _backstops(env):
    return [t for t in env.tasks if t[0].__name__ == '_end_wrap_up']


@pytest.fixture()
def dispatches(monkeypatch):
    """Push-dispatch runs when an agent becomes available: recorded, not run."""
    from app.services.queue_service import QueueService
    seen = []
    monkeypatch.setattr(QueueService, '_push_dispatch_waiting_call',
                        lambda self, agent_id: seen.append(str(agent_id)))
    return seen


# ------------------------------------------------- a tab can't free a call

def test_a_tabs_busy_keeps_the_call_it_is_reserved_for(offer_app):
    assert agent_presence.request_status(offer_app.dana.id, 'busy') == ('busy', None)
    assert _state(offer_app, offer_app.dana)['current_call_id'] == SID


def test_an_agent_whose_tab_reported_busy_is_freed_when_the_call_ends(offer_app):
    """The reservation keeps its call through a reload, so the end finds them."""
    _talking(offer_app)
    agent_presence.request_status(offer_app.dana.id, 'busy')

    _reap(offer_app)

    assert offer_app.status_of(offer_app.dana) == 'after-call'
    assert ('agent_status', {'status': 'after-call', 'user_id': offer_app.dana.id, 'reason': 'wrap_up'},
            str(offer_app.dana.id)) in offer_app.emits
    assert _backstops(offer_app)


def test_another_tab_cannot_make_an_offered_agent_available(offer_app, dispatches):
    assert agent_presence.request_status(offer_app.dana.id, 'available') == ('busy', 'on_call')
    state = _state(offer_app, offer_app.dana)
    assert state['status'] == 'busy' and state['current_call_id'] == SID
    assert dispatches == []


def test_available_while_talking_is_refused_even_if_redis_lost_the_reservation(offer_app):
    _talking(offer_app)
    offer_app.redis.delete(f'agent:{offer_app.dana.id}')

    assert agent_presence.request_status(offer_app.dana.id, 'available') == ('busy', 'on_call')
    assert _state(offer_app, offer_app.dana)['current_call_id'] == SID


def test_break_during_an_offer_turns_it_down(offer_app):
    assert agent_presence.request_status(offer_app.dana.id, 'break') == ('break', None)
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'waiting' and call.assigned_agent_id is None
    assert offer_app.status_of(offer_app.dana) == 'break'
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'declined'},
            str(offer_app.dana.id)) in offer_app.emits


@pytest.mark.parametrize('wanted', ['break', 'offline'])
def test_break_or_offline_while_talking_is_refused(offer_app, wanted):
    _talking(offer_app)
    assert agent_presence.request_status(offer_app.dana.id, wanted) == ('busy', 'on_call')
    assert Call.query.get(offer_app.call.id).status == 'active'


def test_a_reservation_for_an_ended_call_holds_nobody(offer_app, dispatches):
    _ended(offer_app)
    assert agent_presence.request_status(offer_app.dana.id, 'available') == ('available', None)
    assert dispatches == [str(offer_app.dana.id)]


# ------------------------------------------------------------- the end

def test_the_tab_whose_call_ended_starts_wrap_up_and_the_end_backs_it_up(offer_app):
    """Its line is gone before the call's end reaches us."""
    _talking(offer_app)
    assert agent_presence.request_status(offer_app.dana.id, 'after-call') == ('after-call', None)
    assert _state(offer_app, offer_app.dana)['current_call_id'] == SID

    _reap(offer_app)

    assert offer_app.status_of(offer_app.dana) == 'after-call'
    assert _backstops(offer_app)


def _with_webhooks(env):
    from app.api.webhooks import webhooks_bp
    if 'webhooks' not in env.app.blueprints:
        env.app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')


def _call_status_ended(env, headers, monkeypatch):
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: 0)
    _with_webhooks(env)
    return env.app.test_client().post('/api/webhooks/call-status', headers=headers,
                                      json={'params': {'call_id': SID, 'call_state': 'ended'}})


def test_a_call_whose_caller_was_answered_long_before_an_agent_frees_an_offered_agent(
        offer_app, webhook_auth, monkeypatch):
    """The caller's leg is answered (answered_at) by the SWML or the AI long
    before any agent; only the agent talking counts."""
    from datetime import datetime
    offer_app.call.answered_at = datetime.utcnow()
    db.session.commit()

    assert _call_status_ended(offer_app, webhook_auth, monkeypatch).status_code == 200

    assert offer_app.status_of(offer_app.dana) == 'available'


def test_a_call_status_end_while_talking_starts_wrap_up(offer_app, webhook_auth, monkeypatch):
    _talking(offer_app)
    assert _call_status_ended(offer_app, webhook_auth, monkeypatch).status_code == 200
    assert offer_app.status_of(offer_app.dana) == 'after-call'


def test_an_agent_who_ends_the_call_gets_wrap_up_though_the_ended_event_comes_after(
        offer_app, webhook_auth, monkeypatch):
    """End (POST /calls/<id>/end) marks the call completed
    before SignalWire's ended event arrives, so that event can't tell the
    agent was talking; End frees them itself."""
    from types import SimpleNamespace
    from app.api import calls_bp
    import app.api.calls as calls_api
    from app.utils.jwt_utils import generate_tokens
    monkeypatch.setattr(calls_api, 'get_signalwire_api', lambda: SimpleNamespace(end_call=lambda sid: {}))
    offer_app.app.register_blueprint(calls_bp, url_prefix='/api/calls')
    _with_webhooks(offer_app)  # before the first request
    _talking(offer_app)
    agent_presence.request_status(offer_app.dana.id, 'busy')

    resp = offer_app.app.test_client().post(
        f'/api/calls/{offer_app.call.id}/end',
        headers={'Authorization': f"Bearer {generate_tokens(offer_app.dana.id)['access_token']}"})

    assert resp.status_code == 200
    assert offer_app.status_of(offer_app.dana) == 'after-call'
    assert _backstops(offer_app)
    assert _call_status_ended(offer_app, webhook_auth, monkeypatch).status_code == 200
    assert offer_app.status_of(offer_app.dana) == 'after-call'


def test_an_agent_available_past_the_status_expiry_can_still_be_reserved(offer_app):
    """The status record expires after 8 hours with no change; the pool's
    membership doesn't, and presence shows the agent Available, so the
    reservation must not refuse every call they are offered."""
    from app.services.queue_service import QueueService
    kim = offer_app.kim
    redis = offer_app.redis
    redis.delete(f'agent:{kim.id}')
    pool = {str(kim.id)}
    redis.sismember = lambda key, value: key == 'agents:available' and str(value) in pool
    qs = QueueService(redis)

    assert qs.reserve_agent(kim.id, 'after-eight-hours')
    assert json.loads(redis.get(f'agent:{kim.id}'))['current_call_id'] == 'after-eight-hours'

    # Busy, with a stale pool membership: not taken a second time.
    assert not qs.reserve_agent(kim.id, 'another-call')
    # Out of the pool with no record: offline, never reserved.
    pool.clear()
    redis.delete(f'agent:{kim.id}')
    assert not qs.reserve_agent(kim.id, 'a-third-call')


def test_a_reservation_rolled_back_is_announced(offer_app):
    """The reservation announced busy; a dispatch that lost the claim undid
    it in Redis but left every tab showing Busy."""
    from app.services.queue_service import QueueService
    kim = offer_app.kim
    qs = QueueService(offer_app.redis)
    offer_app.redis.set(f'agent:{kim.id}', json.dumps({'status': 'available'}))
    assert qs.reserve_agent(kim.id, 'lost-race')

    qs.unreserve_agent(kim.id, 'lost-race')

    mine = [e for e in offer_app.emits if e[0] == 'agent_status' and e[2] == str(kim.id)]
    assert mine[-1][1]['status'] == 'available'


def test_an_offer_that_ends_unanswered_frees_the_agent(offer_app):
    assert agent_presence.release_from_call(offer_app.dana.id, offer_app.call, talking=False) == 'available'
    assert offer_app.status_of(offer_app.dana) == 'available'


def test_an_agent_on_another_call_is_not_released(offer_app):
    offer_app.redis.set(f'agent:{offer_app.dana.id}',
                        json.dumps({'status': 'busy', 'current_call_id': 'other-call'}))
    assert agent_presence.release_from_call(offer_app.dana.id, offer_app.call, talking=True) is None
    assert _state(offer_app, offer_app.dana)['current_call_id'] == 'other-call'


def test_wrap_up_ends_even_if_no_tab_ends_it(offer_app):
    _talking(offer_app)
    _reap(offer_app)
    [(fn, args)] = _backstops(offer_app)

    fn(*args)

    assert offer_app.status_of(offer_app.dana) == 'available'


@pytest.mark.parametrize('choices', [['break'], ['available', 'after-call']])
def test_a_status_chosen_during_wrap_up_is_not_overridden(offer_app, choices):
    _talking(offer_app)
    _reap(offer_app)
    [(fn, args)] = _backstops(offer_app)
    for choice in choices:
        agent_presence.request_status(offer_app.dana.id, choice)

    fn(*args)

    assert offer_app.status_of(offer_app.dana) == choices[-1]


# ------------------------------------------------------------ announcing

def test_every_change_reaches_the_agents_tabs_and_their_workspace(offer_app):
    kim = offer_app.kim
    agent_presence.request_status(kim.id, 'break')

    assert ('agent_status', {'status': 'break', 'user_id': kim.id}, str(kim.id)) in offer_app.emits
    assert ('agent_online_status', {'agent_id': kim.id, 'status': 'break'},
            workspace_room(kim.workspace_id)) in offer_app.emits


def test_a_platform_agent_is_announced_from_inside_a_calls_workspace(offer_app):
    """A call's end runs in its workspace's context, and an agent with no
    workspace (clone-and-own users, the hosted operator) is still resolved
    and announced there."""
    from app.models import User
    from app.tenancy import workspace_context
    admin = User(email='admin@example.test', password_hash='x', name='Admin', role='admin')
    db.session.add(admin)
    db.session.commit()

    with workspace_context(offer_app.call.workspace_id):
        agent_presence.announce(admin.id, 'after-call')

    assert ('agent_online_status', {'agent_id': admin.id, 'status': 'after-call'},
            workspace_room(None)) in offer_app.emits


def test_an_unresolvable_agent_reaches_no_workspace(offer_app):
    """workspace_room(None) is the default workspace: failing open would
    announce a stranger onto somebody else's wallboard."""
    agent_presence.announce(999999, 'offline')
    assert [e for e in offer_app.emits if e[0] == 'agent_online_status'] == []


def test_a_malformed_agent_id_is_never_announced(offer_app):
    agent_presence.announce('not-an-id', 'offline')
    assert offer_app.emits == []


def test_a_failed_announcement_does_not_fail_the_status_write(offer_app, monkeypatch):
    import app as app_pkg

    def _boom(*_a, **_k):
        raise RuntimeError('socket layer down')

    monkeypatch.setattr(app_pkg.socketio, 'emit', _boom)
    agent_presence.request_status(offer_app.kim.id, 'break')
    assert offer_app.status_of(offer_app.kim) == 'break'


# --------------------------------------------------- one tab answers

def test_only_the_tab_that_answered_first_joins(offer_app):
    assert offer_app.join(offer_app.dana, client_id='tab-a').status_code == 200

    other = offer_app.join(offer_app.dana, client_id='tab-b')
    assert other.status_code == 409 and other.get_json()['code'] == 'offer_gone'
    # The tab that answered may try again (a join that didn't connect).
    assert offer_app.join(offer_app.dana, client_id='tab-a').status_code == 200


def test_a_new_offer_of_the_same_call_can_be_answered_from_any_tab(offer_app):
    assert offer_app.join(offer_app.dana, client_id='tab-a').status_code == 200
    _offer(offer_app)  # re-offered: a new offer id
    assert offer_app.join(offer_app.dana, client_id='tab-b').status_code == 200
