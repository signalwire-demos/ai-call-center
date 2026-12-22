"""GET /api/calls lists the calls an agent is on (not "All quiet" mid-call).

The desktop reloads its live calls with ?status=active&status=ai_active&...,
and replaces its list with the answer. So 'active' has to mean the 'active'
status, and a non-supervisor sees the queue calls routed to them as well as
the calls they own (user_id). A call missing from that answer leaves the
contact page with no call after a reload, and End then hangs up only the
agent's line and puts the caller back in the queue.
"""
from app import db
from app.models import Call

from test_call_transfer import xfer_app  # noqa: F401  (fixture)

LIVE = 'status=active&status=ai_active&status=connecting&status=ringing'


def _call(env, sid, status, owner, agent=None):
    call = Call(workspace_id=env.call.workspace_id, user_id=owner.id, assigned_agent_id=agent.id if agent else None,
                signalwire_call_sid=sid, destination='+15555550200', destination_type='phone',
                direction='inbound', handler_type='human', status=status, queue_id='support')
    db.session.add(call)
    db.session.commit()
    return call


def _listed(env, user, query):
    resp = env.client.get(f'/api/calls?{query}', headers=env.as_user(user))
    assert resp.status_code == 200
    return {c['id'] for c in resp.get_json()['calls']}


def test_an_agent_sees_the_queue_call_they_are_talking_on(xfer_app):
    """Owned by the workspace's account (Sam here), routed to Kim."""
    routed = _call(xfer_app, 'routed-to-kim', 'active', owner=xfer_app.sam, agent=xfer_app.kim)

    assert routed.id in _listed(xfer_app, xfer_app.kim, LIVE)


def test_active_means_active(xfer_app):
    talking = _call(xfer_app, 'talking', 'active', owner=xfer_app.kim, agent=xfer_app.kim)
    legacy = _call(xfer_app, 'legacy', 'answered', owner=xfer_app.kim, agent=xfer_app.kim)

    assert {talking.id, legacy.id} <= _listed(xfer_app, xfer_app.kim, 'status=active')


def test_a_comma_joined_status_counts_as_several(xfer_app):
    talking = _call(xfer_app, 'talking', 'active', owner=xfer_app.kim, agent=xfer_app.kim)

    assert talking.id in _listed(xfer_app, xfer_app.kim, 'status=active,ai_active')


def test_an_agent_does_not_see_another_agents_call(xfer_app):
    _call(xfer_app, 'lees-call', 'active', owner=xfer_app.sam, agent=xfer_app.lee)

    assert _listed(xfer_app, xfer_app.kim, LIVE) == set()


def test_waiting_means_waiting(xfer_app):
    held = _call(xfer_app, 'held', 'waiting', owner=xfer_app.kim)

    assert held.id in _listed(xfer_app, xfer_app.kim, 'status=waiting&status=assigned')


def test_a_call_ringing_in_to_the_ai_is_not_a_waiting_caller(xfer_app):
    """It doesn't count on the Queue tab for the moment before the AI answers."""
    ringing = _call(xfer_app, 'ringing-in', 'ringing', owner=xfer_app.kim)
    ringing.queue_id = None
    ringing.handler_type = 'ai'
    queued = _call(xfer_app, 'ringing-in-a-queue', 'ringing', owner=xfer_app.kim)
    db.session.commit()

    listed = _listed(xfer_app, xfer_app.kim, 'status=waiting,assigned')

    assert ringing.id not in listed
    assert queued.id in listed


def test_a_supervisor_sees_the_floors_live_calls(xfer_app):
    lees = _call(xfer_app, 'lees-call', 'active', owner=xfer_app.dana, agent=xfer_app.lee)

    assert lees.id in _listed(xfer_app, xfer_app.sam, LIVE)
