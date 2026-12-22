"""Who the agent's page is told joined their call.

An interaction conference types every leg that joins as 'customer', the
agent's own line included. Only the caller is announced to the agent as
`customer_routed_to_conference`, with the caller's number: a leg with no
call row (the agent's line) is not. The page looks up a contact from that
event, and a bad one moves the agent off the caller's page mid-call.
"""
import json

from app import db
from app.models import Call, Conference

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_caller_presence import CONF, SID, _event, webhook_auth  # noqa: F401  (fixture)


def _conference(env):
    db.session.add(Conference(conference_name=CONF, conference_type='interaction',
                              owner_user_id=env.dana.id, status='active', call_id=SID))
    db.session.commit()


def _routed(env):
    return [(data, room) for event, data, room in env.emits if event == 'customer_routed_to_conference']


def test_the_caller_joining_is_announced_with_what_the_page_reads(offer_app, webhook_auth):
    _conference(offer_app)
    call = Call.query.get(offer_app.call.id)
    call.from_number = '+15555550111'
    db.session.commit()
    assert _event(offer_app, webhook_auth, 'participant-join', SID).status_code == 200
    [(data, room)] = _routed(offer_app)
    assert room == str(offer_app.dana.id)
    # The call_assignment shape: call_id is the SID, call_db_id the row.
    assert data['call_id'] == SID and data['call_db_id'] == offer_app.call.id
    assert data['caller_number'] == '+15555550111'
    assert data['customer_info']['phone'] == '+15555550111'
    assert data['queue_id'] == 'support'


def test_the_agents_own_line_is_not_announced_as_the_customer(offer_app, webhook_auth):
    _conference(offer_app)
    offer_app.redis.set('conf_member:agent-leg-9', json.dumps({
        'agent_id': offer_app.dana.id, 'type': None, 'call_db_id': offer_app.call.id}))
    assert _event(offer_app, webhook_auth, 'participant-join', 'agent-leg-9').status_code == 200
    assert _routed(offer_app) == []


def test_a_leg_with_no_call_row_is_not_announced_as_the_customer(offer_app, webhook_auth):
    _conference(offer_app)
    assert _event(offer_app, webhook_auth, 'participant-join', 'some-other-leg').status_code == 200
    assert _routed(offer_app) == []


def test_an_outbound_call_announces_the_number_we_dialled(offer_app, webhook_auth):
    _conference(offer_app)
    call = Call.query.get(offer_app.call.id)
    call.direction, call.from_number, call.destination = 'outbound', '+15555550200', '+15555550123'
    db.session.commit()
    assert _event(offer_app, webhook_auth, 'participant-join', SID).status_code == 200
    [(data, _room)] = _routed(offer_app)
    assert data['caller_number'] == '+15555550123'
    assert data['customer_info']['phone'] == '+15555550123'
