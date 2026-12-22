"""An agent's page going away mid-call hands the caller on at once.

A reload or a closed tab can't keep its WebRTC call, and SignalWire is not
told: the agent's leg stays up about 60 s, until its media times out, with
the caller in silence. So the page reports it as it unloads (POST
/api/conferences/<name>/agent-left), and ending the leg ends the conference,
which requeues the caller.
"""
import pytest

from app import db
from app.models import CallLeg
from app.utils.jwt_utils import generate_tokens

from test_call_offers import offer_app  # noqa: F401  (fixture)

CONF = 'interaction-caller-leg-1'


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch):
    # The leave token is an HMAC under the internal signing secret; CI may
    # not have one in its environment.
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'agent-left-test-secret')


def _left(env, user, client_id='page-A'):
    return env.app.test_client().post(
        f'/api/conferences/{CONF}/agent-left', json={'client_id': client_id},
        headers={'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"})


def _talking(env, answered_on='page-A'):
    """Dana answered on ``answered_on`` (None: a join that claims nothing,
    like a takeover) and is talking on her leg. Returns the leave token the
    Answer handed her page."""
    leave_token = None
    if answered_on:
        resp = env.join(env.dana, client_id=answered_on)
        assert resp.status_code == 200
        leave_token = resp.get_json().get('leave_token')
    env.call.status = 'active'
    db.session.add(CallLeg(call_id=env.call.id, leg_type='human_agent', leg_number=1, user_id=env.dana.id,
                           status='active', conference_name=CONF, signalwire_sid='dana-leg'))
    db.session.commit()
    return leave_token


def _left_with_token(env, body):
    """No access token at all: it may have expired during the call."""
    return env.app.test_client().post(f'/api/conferences/{CONF}/agent-left', json=body)


def test_the_page_that_answered_leaving_ends_the_agents_leg(offer_app):
    _talking(offer_app)

    resp = _left(offer_app, offer_app.dana)

    assert resp.get_json() == {'ended': True}
    assert offer_app.hangups == ['dana-leg']


def test_another_tab_of_the_agent_leaving_changes_nothing(offer_app):
    _talking(offer_app)

    resp = _left(offer_app, offer_app.dana, client_id='page-B')

    assert resp.get_json()['ended'] is False
    assert offer_app.hangups == []


def test_a_join_that_claims_nothing_still_counts_for_the_agent_on_the_call(offer_app):
    _talking(offer_app, answered_on=None)

    assert _left(offer_app, offer_app.dana).get_json() == {'ended': True}
    assert offer_app.hangups == ['dana-leg']


def test_someone_not_handling_the_call_changes_nothing(offer_app):
    _talking(offer_app)

    assert _left(offer_app, offer_app.kim).get_json()['ended'] is False
    assert offer_app.hangups == []


def test_a_call_still_only_offered_is_left_alone(offer_app):
    """Not answered yet: there's no leg to end, and the offer's own timer
    and the page's reload handling cover it."""
    assert _left(offer_app, offer_app.dana).get_json()['ended'] is False
    assert offer_app.hangups == []


# The request carries a leave token as well as the access token: the access
# token can expire during a long call, an unloading page can't refresh it,
# and a 401 would leave the caller to the media timeout after all.

def test_the_answers_leave_token_works_without_an_access_token(offer_app):
    token = _talking(offer_app)
    assert token

    resp = _left_with_token(offer_app, {'client_id': 'page-A', 'agent_id': offer_app.dana.id,
                                        'leave_token': token})

    assert resp.get_json() == {'ended': True}
    assert offer_app.hangups == ['dana-leg']


def test_a_leave_token_is_bound_to_its_page_and_agent(offer_app):
    token = _talking(offer_app)

    for body in ({'client_id': 'page-B', 'agent_id': offer_app.dana.id, 'leave_token': token},
                 {'client_id': 'page-A', 'agent_id': offer_app.kim.id, 'leave_token': token},
                 {'client_id': 'page-A', 'agent_id': offer_app.dana.id, 'leave_token': 'f' * 32},
                 {'client_id': 'page-A'}):
        assert _left_with_token(offer_app, body).status_code == 401
    assert offer_app.hangups == []
