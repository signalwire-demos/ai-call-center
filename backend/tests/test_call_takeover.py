"""Taking a call over from the AI (app/services/call_takeover).

Minting the join token changes nothing: the call becomes the supervisor's
only when their line joins, and the caller is then brought into the
conference with them, so a caller who hangs up later ends a call that is
tracked as human. One supervisor holds the claim at a time, and a dial or
move that fails leaves the call with the AI, not marked human with the AI
still talking.
"""
import json

import pytest

from app import db
from app.models import Call, CallLeg, User
from app.utils.jwt_utils import generate_tokens

from test_call_offers import offer_app  # noqa: F401  (fixture)

SID = 'caller-leg-1'


@pytest.fixture()
def ai_call(offer_app):
    """The fixture's call, still with the AI, and a supervisor watching it."""
    call = offer_app.call
    call.status, call.handler_type, call.assigned_agent_id = 'ai_active', 'ai', None
    call.conference_name = None
    db.session.add(CallLeg(call_id=call.id, leg_type='ai_agent', leg_number=1,
                           signalwire_sid=SID, status='active'))
    sam = User(workspace_id=call.workspace_id, email='sam@example.test', password_hash='x', name='Sam',
               role='supervisor', signalwire_address='/private/sam')
    lee = User(workspace_id=call.workspace_id, email='lee@example.test', password_hash='x', name='Lee',
               role='supervisor', signalwire_address='/private/lee')
    db.session.add_all([sam, lee])
    db.session.commit()
    from app.api import calls_bp
    if 'calls' not in offer_app.app.blueprints:
        offer_app.app.register_blueprint(calls_bp, url_prefix='/api/calls')
    offer_app.sam, offer_app.lee = sam, lee
    return offer_app


def _take(env, user):
    return env.app.test_client().post(
        f'/api/calls/{SID}/takeover',
        headers={'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"})


def _joined(env, user, leg_sid='sup-leg-1'):
    """Their join document was served, then the conference reports the join."""
    from app.api import conferences
    env.redis.set(f'conf_member:{leg_sid}', json.dumps({
        'agent_id': user.id, 'type': 'takeover', 'call_db_id': env.call.id}))
    conferences._track_interaction_member(f'interaction-{SID}', 'join', leg_sid)
    db.session.expire_all()
    return Call.query.get(env.call.id)


# ------------------------------------------------------------- the claim

def test_taking_over_changes_nothing_until_the_supervisors_line_joins(ai_call):
    resp = _take(ai_call, ai_call.sam)

    assert resp.status_code == 200
    assert resp.get_json()['conference_name'] == f'interaction-{SID}'
    call = Call.query.get(ai_call.call.id)
    assert (call.status, call.handler_type, call.assigned_agent_id) == ('ai_active', 'ai', None)
    assert CallLeg.query.filter_by(call_id=call.id, leg_type='ai_agent', status='active').count() == 1
    assert ai_call.moves == []  # the caller is still with the AI


def test_the_takeover_hands_the_page_a_leave_token(ai_call, monkeypatch):
    """So the supervisor's page can say, as it unloads, that its leg is gone
    (conferences.agent_left_conference) even with an expired access token."""
    from app.utils.url_utils import verify_agent_leave_token
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'takeover-test-secret')
    resp = ai_call.app.test_client().post(
        f'/api/calls/{SID}/takeover', json={'client_id': 'sup-page'},
        headers={'Authorization': f"Bearer {generate_tokens(ai_call.sam.id)['access_token']}"})

    token = resp.get_json()['leave_token']
    assert verify_agent_leave_token(ai_call.call.id, ai_call.sam.id, 'sup-page', token)
    assert not verify_agent_leave_token(ai_call.call.id, ai_call.sam.id, 'other-page', token)


def test_only_one_supervisor_takes_a_call_over(ai_call):
    assert _take(ai_call, ai_call.sam).status_code == 200

    second = _take(ai_call, ai_call.lee)

    assert second.status_code == 409
    assert second.get_json()['error'] == 'Sam is already taking over this call.'
    assert _take(ai_call, ai_call.sam).status_code == 200  # their own retry


def test_taking_over_needs_leave_to_listen_to_ai_calls(ai_call):
    """An agent (no can_listen_ai_calls by default) can't hijack an AI call."""
    assert _take(ai_call, ai_call.dana).status_code == 403


def test_a_call_no_longer_with_the_ai_cannot_be_taken_over(ai_call):
    ai_call.call.handler_type = 'human'
    db.session.commit()
    assert _take(ai_call, ai_call.sam).status_code == 409


def test_a_failed_dial_lets_someone_else_take_it_over(ai_call):
    _take(ai_call, ai_call.sam)
    from app.services import call_takeover
    call_takeover.cancel(SID, ai_call.sam.id)
    assert _take(ai_call, ai_call.lee).status_code == 200


def test_a_second_tab_of_the_same_supervisor_is_turned_away_before_it_joins(ai_call):
    """Two tabs of one supervisor both claim it, each with a join token. The
    second is turned away before it joins: joining and then being hung up,
    its leaving would end the conference the first had just taken over."""
    from app.services import call_takeover
    first = _take(ai_call, ai_call.sam).get_json()['token']
    second = _take(ai_call, ai_call.sam).get_json()['token']
    call_id = ai_call.call.id

    assert call_takeover.admit_join(call_id, first)
    assert call_takeover.admit_join(call_id, first)       # SignalWire asks again
    assert not call_takeover.admit_join(call_id, second)

    # The refused tab gives up: the joining tab's claim holds.
    call_takeover.cancel(SID, ai_call.sam.id, call_id=call_id, token=second)
    assert call_takeover.pending(SID) == ai_call.sam.id
    assert call_takeover.admit_join(call_id, first)
    # A cancel naming no token, or from someone else, can't free it either.
    call_takeover.cancel(SID, ai_call.sam.id, call_id=call_id)
    call_takeover.cancel(SID, ai_call.lee.id, call_id=call_id)
    assert call_takeover.pending(SID) == ai_call.sam.id
    assert not call_takeover.admit_join(call_id, second)
    # The joining tab's dial fails too: now someone else can take it over.
    call_takeover.cancel(SID, ai_call.sam.id, call_id=call_id, token=first)
    assert _take(ai_call, ai_call.lee).status_code == 200


# ------------------------------------------------------------ the commit

def test_the_supervisors_join_hands_the_call_over_and_brings_the_caller_in(ai_call):
    _take(ai_call, ai_call.sam)

    call = _joined(ai_call, ai_call.sam)

    assert (call.status, call.handler_type, call.assigned_agent_id) == ('active', 'human', ai_call.sam.id)
    assert call.conference_name == f'interaction-{SID}'
    assert CallLeg.query.filter_by(call_id=call.id, leg_type='ai_agent', status='active').count() == 0
    leg = CallLeg.query.filter_by(call_id=call.id, leg_type='human_agent').one()
    assert (leg.user_id, leg.signalwire_sid, leg.status) == (ai_call.sam.id, 'sup-leg-1', 'active')
    assert ai_call.moves and ai_call.moves[0][0] == SID  # out of the AI, into the conference
    state = json.loads(ai_call.redis.get(f'agent:{ai_call.sam.id}'))
    assert (state['status'], state['current_call_id']) == ('busy', SID)
    from app.services import call_takeover
    assert call_takeover.pending(SID) is None


def test_a_join_with_someone_elses_claim_hangs_up_and_changes_nothing(ai_call):
    _take(ai_call, ai_call.sam)

    call = _joined(ai_call, ai_call.lee, leg_sid='lee-leg')

    assert (call.status, call.handler_type) == ('ai_active', 'ai')
    assert ai_call.hangups == ['lee-leg']
    assert ai_call.moves == []


def test_a_join_after_the_caller_hung_up_hangs_the_supervisor_up(ai_call):
    _take(ai_call, ai_call.sam)
    ai_call.call.status = 'ended'
    db.session.commit()

    _joined(ai_call, ai_call.sam)

    assert ai_call.hangups == ['sup-leg-1']
    assert ai_call.moves == []


def test_a_browser_cannot_make_a_call_with_the_ai_active(ai_call):
    """Its dial answered isn't the takeover: the conference's join is."""
    resp = ai_call.app.test_client().put(
        f'/api/calls/{ai_call.call.id}/status', json={'status': 'active'},
        headers={'Authorization': f"Bearer {generate_tokens(ai_call.sam.id)['access_token']}"})

    assert resp.status_code == 200 and resp.get_json().get('ignored') is True
    call = Call.query.get(ai_call.call.id)
    assert (call.status, call.handler_type) == ('ai_active', 'ai')


# ------------------------------ a repeated join, a caller who can't move

def test_the_same_join_reported_again_keeps_the_takeover(ai_call):
    """Their member ends the conference on exit: hanging them up on a
    repeated callback would have ended the call."""
    _take(ai_call, ai_call.sam)
    _joined(ai_call, ai_call.sam)

    call = _joined(ai_call, ai_call.sam)

    assert (call.status, call.assigned_agent_id) == ('active', ai_call.sam.id)
    assert ai_call.hangups == []


def test_a_caller_who_cannot_be_moved_stays_with_the_ai(ai_call, monkeypatch):
    """Unlike a holding caller, one with the AI fetches nothing that would
    bring them in later: the call goes back as it was."""
    from app.services import queue_dispatch
    monkeypatch.setattr(queue_dispatch, 'bring_caller_to_agent', lambda call, base_url: False)
    ai_call.redis.set(f'agent:{ai_call.sam.id}', json.dumps({'status': 'offline'}))
    from app.services import call_takeover
    token = _take(ai_call, ai_call.sam).get_json()['token']
    assert call_takeover.admit_join(ai_call.call.id, token)    # their line's join document

    call = _joined(ai_call, ai_call.sam)

    assert (call.status, call.handler_type, call.assigned_agent_id) == ('ai_active', 'ai', None)
    assert CallLeg.query.filter_by(call_id=call.id, leg_type='ai_agent', status='active').count() == 1
    assert ai_call.hangups == ['sup-leg-1']
    assert json.loads(ai_call.redis.get(f'agent:{ai_call.sam.id}'))['status'] == 'offline'
    assert call_takeover.pending(SID) is None
    # Its joining line went too: a retry gets in.
    retry = _take(ai_call, ai_call.sam).get_json()['token']
    assert call_takeover.admit_join(call.id, retry)


# --------------------------- failed moves, busy supervisors, translation

def test_a_call_that_ended_while_the_move_failed_stays_ended(ai_call, monkeypatch):
    from app.services import queue_dispatch

    def _caller_hangs_up_meanwhile(call, base_url):
        Call.query.filter_by(id=call.id).update({'status': 'ended'})
        return False

    monkeypatch.setattr(queue_dispatch, 'bring_caller_to_agent', _caller_hangs_up_meanwhile)
    _take(ai_call, ai_call.sam)

    call = _joined(ai_call, ai_call.sam)

    assert call.status == 'ended'
    assert CallLeg.query.filter_by(call_id=call.id, status='active').count() == 0
    assert ai_call.hangups == ['sup-leg-1']


def test_a_failed_takeover_gives_the_supervisor_back_their_reservation(ai_call, monkeypatch):
    from app.services import queue_dispatch
    monkeypatch.setattr(queue_dispatch, 'bring_caller_to_agent', lambda call, base_url: False)
    ai_call.redis.set(f'agent:{ai_call.sam.id}',
                      json.dumps({'status': 'after-call', 'current_call_id': 'their-last-call'}))
    _take(ai_call, ai_call.sam)

    _joined(ai_call, ai_call.sam)

    state = json.loads(ai_call.redis.get(f'agent:{ai_call.sam.id}'))
    assert (state['status'], state['current_call_id']) == ('after-call', 'their-last-call')


def test_someone_on_a_call_cannot_take_over_another(ai_call):
    from datetime import datetime
    other = Call(workspace_id=ai_call.call.workspace_id, user_id=ai_call.sam.id,
                 assigned_agent_id=ai_call.sam.id, signalwire_call_sid='sams-live-call',
                 destination='+15555550300', destination_type='phone', direction='inbound',
                 handler_type='human', status='active', created_at=datetime.utcnow())
    db.session.add(other)
    db.session.commit()

    resp = _take(ai_call, ai_call.sam)

    assert resp.status_code == 409
    assert "You're on a call" in resp.get_json()['error']


def test_a_takeover_turns_translation_on_for_a_supervisor_who_needs_it(ai_call):
    """Translation is decided for whoever gets the call, takeovers too."""
    ai_call.call.caller_language = 'es-ES'
    ai_call.sam.languages = ['en-US']
    db.session.commit()
    _take(ai_call, ai_call.sam)

    call = _joined(ai_call, ai_call.sam)

    assert call.needs_translation is True
