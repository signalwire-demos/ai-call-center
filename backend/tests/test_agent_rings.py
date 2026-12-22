"""Backup and escalation rings.

A ring into someone else's call reserves the agent rung, so a queue offer
can't land on them meanwhile and replace the ring on their screen (one
banner slot). Turning a ring down ends it at once rather than after its
full 25 s. Escalation rings a supervisor who can answer (an available one
first, else one with a browser open), and nobody rather than one who can't.
"""
from app import db
from app.models import Call, CallLeg
from app.services import call_offers
from app.services.queue_service import QueueService

from test_call_offers import _expire, _offer, offer_app  # noqa: F401  (fixture)
from test_queue_delegation import (  # noqa: F401  (fixtures)
    QUEUE_SLUG, app, make_workspace, redis, seed_agent, seed_queue,
)


def _backup_leg(env, agent):
    leg = CallLeg(call_id=env.call.id, leg_type='backup', leg_number=2, user_id=agent.id,
                  status='connecting', conference_name=env.call.conference_name)
    db.session.add(leg)
    db.session.commit()
    return leg


# ----------------------------------------------------------- the ring

def test_a_ring_holds_the_agent_until_it_is_answered_turned_down_or_over(offer_app):
    _backup_leg(offer_app, offer_app.kim)
    _offer(offer_app, kind='join', agent=offer_app.kim)
    assert call_offers.ringing(offer_app.kim.id)

    _expire(offer_app, kind='join', agent=offer_app.kim)

    assert not call_offers.ringing(offer_app.kim.id)


def test_turning_a_ring_down_ends_it_at_once(offer_app):
    leg = _backup_leg(offer_app, offer_app.kim)
    _offer(offer_app, kind='join', agent=offer_app.kim)

    assert call_offers.decline_ring(offer_app.call, offer_app.kim.id)

    assert CallLeg.query.get(leg.id).status != 'connecting'
    assert not call_offers.ringing(offer_app.kim.id)
    assert ('call_assignment_withdrawn', {'call_db_id': offer_app.call.id, 'reason': 'declined'},
            str(offer_app.kim.id)) in offer_app.emits


def test_the_banners_decline_turns_a_ring_down(offer_app, monkeypatch):
    """The decline is accepted although the call isn't the rung agent's own,
    so the ring doesn't stay up until it expires."""
    from app.services import callcenter_socketio
    _backup_leg(offer_app, offer_app.kim)
    _offer(offer_app, kind='join', agent=offer_app.kim)
    monkeypatch.setattr(callcenter_socketio, 'verify_token', lambda _t: offer_app.kim.id)
    errors = []
    monkeypatch.setattr(callcenter_socketio, 'emit', lambda event, data=None, **_k: errors.append(data))

    callcenter_socketio.handle_reject_call_assignment(
        {'token': 't', 'call_id': offer_app.call.signalwire_call_sid})

    assert errors == []
    assert not call_offers.ringing(offer_app.kim.id)
    # The call itself stays with its agent.
    assert Call.query.get(offer_app.call.id).assigned_agent_id == offer_app.dana.id


# ----------------------------------------------------- routing passes by

def test_dispatch_and_reservations_pass_by_an_agent_being_rung(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    rung = seed_agent(workspace, redis, 'rung', ['en-US'])
    free = seed_agent(workspace, redis, 'free', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(rung.id), 'available')
    redis.set(f'ringing:{rung.id}', 'someone-elses-call')

    assert qs.get_available_agents(QUEUE_SLUG) == [str(free.id)]
    assert qs.reserve_agent(rung.id, 'a-queue-call') is False


# ------------------------------------------------------------- escalation

def _supervisor(workspace, redis, name, status, browser=True):
    user = seed_agent(workspace, redis, name, ['en-US'], available=False)
    user.role = 'supervisor'
    db.session.commit()
    QueueService(redis, workspace_id=workspace.id).set_agent_status(str(user.id), status)
    if not browser:
        redis.delete(f'agent_synthetic:{user.id}')
    return user


def test_escalation_rings_an_available_supervisor_first(app, redis):
    from app.api.call_control import _pick_supervisor
    workspace = make_workspace()
    seed_queue(workspace)
    watching = _supervisor(workspace, redis, 'watching', 'offline')
    available = _supervisor(workspace, redis, 'available', 'available')

    assert _pick_supervisor(QueueService(redis), [watching, available]) == available


def test_escalation_rings_a_supervisor_outside_queue_routing_with_a_browser_open(app, redis):
    from app.api.call_control import _pick_supervisor
    workspace = make_workspace()
    seed_queue(workspace)
    gone = _supervisor(workspace, redis, 'gone', 'offline', browser=False)
    watching = _supervisor(workspace, redis, 'watching', 'offline')

    assert _pick_supervisor(QueueService(redis), [gone, watching]) == watching


def test_escalation_rings_nobody_rather_than_someone_who_cannot_answer(app, redis):
    from app.api.call_control import _pick_supervisor
    workspace = make_workspace()
    seed_queue(workspace)
    gone = _supervisor(workspace, redis, 'gone', 'offline', browser=False)
    resting = _supervisor(workspace, redis, 'resting', 'break')
    rung = _supervisor(workspace, redis, 'rung', 'offline')
    redis.set(f'ringing:{rung.id}', 'another-escalation')

    assert _pick_supervisor(QueueService(redis), [gone, resting, rung]) is None
