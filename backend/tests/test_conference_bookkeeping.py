"""An interaction conference's records, kept from SignalWire's own events.

- SignalWire types every leg that joins as the customer, the agent's own
  line included, so each leg is recorded as who it is from our own records.
- The conference row ends on SignalWire's conference-end event, not only
  when the reaper (or the cXML call-status path) runs, so a call an agent
  hangs up doesn't leave its conference 'active'.
- A backup agent's or supervisor's leg leaves 'connecting' when they join.
"""
import json

import pytest

from app import db
from app.models import Call, CallLeg, Conference, ConferenceParticipant
from app.utils.jwt_utils import generate_tokens

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_caller_presence import CONF, SID, webhook_auth  # noqa: F401  (fixture)

RUN = 'run-1'


@pytest.fixture(autouse=True)
def _redis_sets(offer_app, monkeypatch):
    """The shared fake's sets are no-ops; the runs a conference has ended are
    one."""
    sets, redis = {}, offer_app.redis
    monkeypatch.setattr(redis, 'sadd', lambda key, *m: sets.setdefault(key, set()).update(m), raising=False)
    monkeypatch.setattr(redis, 'srem', lambda key, *m: sets.get(key, set()).difference_update(m), raising=False)
    monkeypatch.setattr(redis, 'sismember', lambda key, m: m in sets.get(key, ()), raising=False)


def _conference(env, status='active'):
    db.session.add(Conference(conference_name=CONF, conference_type='interaction', owner_user_id=env.dana.id,
                              status=status, call_id=SID, workspace_id=env.call.workspace_id))
    db.session.commit()


def _event(env, headers, status, leg=None, run=RUN, at=None):
    """A relay-format conference event, as SignalWire sends them."""
    params = {'status': status, 'name': CONF, 'conference_id': run}
    if leg:
        params['call_id'] = leg
    body = {'event_type': 'calling.conference', 'params': params}
    if at is not None:
        body['timestamp'] = at
    return env.app.test_client().post(f'/api/conferences/{CONF}/status', headers=headers, json=body)


def _member(env, leg, user, join_type=None):
    """What agent-conference records when it serves a join document."""
    env.redis.set(f'conf_member:{leg}', json.dumps({
        'agent_id': user.id, 'type': join_type, 'call_db_id': env.call.id}))


def _participant(leg):
    return ConferenceParticipant.query.filter_by(call_sid=leg).one()


# -- who joined ---------------------------------------------------------------

def test_each_leg_is_recorded_as_who_it_is(offer_app, webhook_auth):
    _conference(offer_app)
    call = Call.query.get(offer_app.call.id)
    call.from_number = '+15555550111'
    db.session.commit()
    _member(offer_app, 'agent-leg', offer_app.dana)
    _member(offer_app, 'backup-leg', offer_app.kim, 'backup')
    _member(offer_app, 'whisper-leg', offer_app.kim, 'whisper')
    for leg in (SID, 'agent-leg', 'backup-leg', 'whisper-leg'):
        assert _event(offer_app, webhook_auth, 'participant-join', leg).status_code == 200

    caller = _participant(SID)
    assert (caller.participant_type, caller.call_id) == ('customer', offer_app.call.id)
    agent = _participant('agent-leg')
    assert (agent.participant_type, agent.participant_id) == ('agent', str(offer_app.dana.id))
    assert _participant('backup-leg').participant_type == 'backup'
    assert _participant('whisper-leg').participant_type == 'supervisor'
    # What the call's page lists: the caller's number and the agent's name.
    assert caller.to_dict()['displayName'] == '+15555550111'
    assert agent.to_dict()['displayName'] == 'Dana'
    # Found as the agent, which return and transfer close and mute acts on.
    from app.api.call_control import _find_agent_participant
    assert _find_agent_participant(Call.query.get(offer_app.call.id), offer_app.dana.id) == agent


def test_a_leg_nobody_can_place_is_still_recorded(offer_app, webhook_auth):
    _conference(offer_app)
    assert _event(offer_app, webhook_auth, 'participant-join', 'stray-leg').status_code == 200
    assert _participant('stray-leg').participant_type == 'customer'


# -- the conference's own start and end -------------------------------------

def test_the_row_ends_when_signalwire_says_the_conference_did(offer_app, webhook_auth):
    _conference(offer_app)
    _member(offer_app, 'agent-leg', offer_app.dana)
    _event(offer_app, webhook_auth, 'participant-join', SID)
    _event(offer_app, webhook_auth, 'participant-join', 'agent-leg')

    offer_app.emits.clear()
    assert _event(offer_app, webhook_auth, 'conference-end').status_code == 200
    conference = Conference.get_by_name(CONF)
    assert conference.status == 'ended' and conference.ended_at is not None
    assert {p.status for p in ConferenceParticipant.query.all()} == {'left'}
    # The call's page is told each of them left.
    left = [(data['participant']['callSid'], room) for event, data, room in offer_app.emits
            if event == 'conference_participant_left']
    assert sorted(left) == [('agent-leg', f'conference:{CONF}'), (SID, f'conference:{CONF}')]
    # A leave arriving after the end (SignalWire can send the agent's that
    # late) has nothing left to do.
    resp = _event(offer_app, webhook_auth, 'participant-leave', 'agent-leg')
    assert resp.get_json() == {'status': 'conference_ended'}


def test_a_returned_callers_conference_reopens_and_ignores_a_late_end_of_the_first_run(offer_app, webhook_auth):
    _conference(offer_app)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1')
    _event(offer_app, webhook_auth, 'conference-end', run='run-1')
    assert Conference.get_by_name(CONF).status == 'ended'

    # The next agent answers: the caller is brought back to the same name.
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-2')
    conference = Conference.get_by_name(CONF)
    assert (conference.status, conference.ended_at) == ('active', None)
    assert ConferenceParticipant.query.filter_by(call_sid=SID, status='active').count() == 1

    _event(offer_app, webhook_auth, 'conference-end', run='run-1')
    assert Conference.get_by_name(CONF).status == 'active'
    _event(offer_app, webhook_auth, 'conference-end', run='run-2')
    assert Conference.get_by_name(CONF).status == 'ended'


def test_a_repeated_join_of_an_ended_run_does_not_reopen_it(offer_app, webhook_auth):
    _conference(offer_app)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1')
    _event(offer_app, webhook_auth, 'conference-end', run='run-1')
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1')  # delivered again
    _event(offer_app, webhook_auth, 'conference-start', run='run-1')
    assert Conference.get_by_name(CONF).status == 'ended'
    assert ConferenceParticipant.query.filter_by(status='active').count() == 0


def test_a_late_join_of_an_older_run_does_not_take_over(offer_app, webhook_auth):
    _conference(offer_app)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1', at=100.0)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-2', at=200.0)
    # Run 1's other join, delivered after run 2 began.
    _event(offer_app, webhook_auth, 'participant-join', 'agent-leg', run='run-1', at=101.0)
    # Run 2's end still closes the row: run 1 did not become the current run.
    _event(offer_app, webhook_auth, 'conference-end', run='run-2', at=300.0)
    assert Conference.get_by_name(CONF).status == 'ended'


def test_events_of_an_earlier_run_do_not_touch_the_reopened_conference(offer_app, webhook_auth):
    _conference(offer_app)
    _member(offer_app, 'first-agent-leg', offer_app.dana)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1', at=100.0)
    _event(offer_app, webhook_auth, 'participant-join', 'first-agent-leg', run='run-1', at=101.0)
    _event(offer_app, webhook_auth, 'conference-end', run='run-1', at=200.0)
    # The caller is brought to the next agent: run 2.
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-2', at=300.0)
    offer_app.emits.clear()

    # Run 1's events, delivered again: the first agent joining, the caller leaving.
    assert _event(offer_app, webhook_auth, 'participant-join', 'first-agent-leg', run='run-1',
                  at=101.0).get_json() == {'status': 'ignored'}
    assert _event(offer_app, webhook_auth, 'participant-leave', SID, run='run-1',
                  at=150.0).get_json() == {'status': 'ignored'}
    assert ConferenceParticipant.query.filter_by(call_sid='first-agent-leg', status='active').count() == 0
    assert ConferenceParticipant.query.filter_by(call_sid=SID, status='active').count() == 1
    assert [e for e, _d, _r in offer_app.emits if e.startswith('conference_participant')] == []


def test_a_late_leave_of_an_earlier_run_still_ends_that_lines_leg(offer_app, webhook_auth):
    _conference(offer_app)
    _member(offer_app, 'kim-leg', offer_app.kim, 'backup')
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1', at=100.0)
    _event(offer_app, webhook_auth, 'participant-join', 'kim-leg', run='run-1', at=110.0)
    _event(offer_app, webhook_auth, 'conference-end', run='run-1', at=200.0)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-2', at=300.0)

    # The backup's leave of run 1 arrives after run 2 began.
    assert _event(offer_app, webhook_auth, 'participant-leave', 'kim-leg', run='run-1',
                  at=150.0).get_json() == {'status': 'ignored'}
    db.session.expire_all()
    leg = CallLeg.query.filter_by(leg_type='backup').one()
    assert (leg.status, leg.transition_reason) == ('completed', 'left')
    assert ConferenceParticipant.query.filter_by(call_sid=SID, status='active').count() == 1


def test_a_new_run_arriving_before_the_last_ones_end_retires_its_people(offer_app, webhook_auth):
    _conference(offer_app)
    _member(offer_app, 'first-agent-leg', offer_app.dana)
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-1', at=100.0)
    _event(offer_app, webhook_auth, 'participant-join', 'first-agent-leg', run='run-1', at=101.0)
    offer_app.emits.clear()
    # Run 2's first event is delivered before run 1's leaves and end.
    _event(offer_app, webhook_auth, 'participant-join', SID, run='run-2', at=300.0)
    assert ConferenceParticipant.query.filter_by(call_sid='first-agent-leg', status='active').count() == 0
    assert ConferenceParticipant.query.filter_by(call_sid=SID, status='active').count() == 1
    left = [d['participant']['callSid'] for e, d, _r in offer_app.emits if e == 'conference_participant_left']
    assert sorted(left) == sorted(['first-agent-leg', SID])
    # Run 1's late leave and end change nothing.
    _event(offer_app, webhook_auth, 'participant-leave', 'first-agent-leg', run='run-1', at=200.0)
    _event(offer_app, webhook_auth, 'conference-end', run='run-1', at=201.0)
    assert Conference.get_by_name(CONF).status == 'active'
    assert ConferenceParticipant.query.filter_by(call_sid=SID, status='active').count() == 1


def test_a_run_kept_as_a_bare_id_still_counts(offer_app, webhook_auth):
    # How the current run was first recorded: its id alone, no start time.
    _conference(offer_app)
    offer_app.redis.set(f'conference_instance:{CONF}', 'run-2')
    _event(offer_app, webhook_auth, 'conference-end', run='run-1')
    assert Conference.get_by_name(CONF).status == 'active'
    _event(offer_app, webhook_auth, 'conference-end', run='run-2')
    assert Conference.get_by_name(CONF).status == 'ended'


def test_bringing_a_call_back_to_a_conference_reopens_its_row(offer_app):
    # The name is unique: a second row for it could not be inserted.
    _conference(offer_app, status='ended')
    conference = Conference.create_interaction_conference(call_id=SID, queue_id='support')
    db.session.commit()
    assert conference.status == 'active' and conference.ended_at is None
    assert Conference.query.filter_by(conference_name=CONF).count() == 1


# -- legs of people rung into the call ----------------------------------------

@pytest.mark.parametrize('join_type, leg_type', [('backup', 'backup'), ('escalation', 'supervisor')])
def test_a_rung_persons_leg_is_live_while_they_are_in(offer_app, webhook_auth, join_type, leg_type):
    _conference(offer_app)
    db.session.add(CallLeg(call_id=offer_app.call.id, leg_type=leg_type, leg_number=2, user_id=offer_app.kim.id,
                           status='connecting', conference_name=CONF))
    db.session.commit()
    _member(offer_app, 'kim-leg', offer_app.kim, join_type)

    _event(offer_app, webhook_auth, 'participant-join', 'kim-leg')
    leg = CallLeg.query.filter_by(leg_type=leg_type).one()
    assert (leg.status, leg.signalwire_sid) == ('active', 'kim-leg')

    _event(offer_app, webhook_auth, 'participant-leave', 'kim-leg')
    db.session.expire_all()
    leg = CallLeg.query.filter_by(leg_type=leg_type).one()
    assert (leg.status, leg.transition_reason) == ('completed', 'left')
    assert leg.ended_at is not None


def test_a_repeated_join_records_one_leg(offer_app, webhook_auth):
    _conference(offer_app)
    db.session.add(CallLeg(call_id=offer_app.call.id, leg_type='backup', leg_number=2, user_id=offer_app.kim.id,
                           status='connecting', conference_name=CONF))
    db.session.commit()
    _member(offer_app, 'kim-leg', offer_app.kim, 'backup')
    _member(offer_app, 'agent-leg', offer_app.dana)
    for _ in range(2):
        _event(offer_app, webhook_auth, 'participant-join', 'kim-leg')
        _event(offer_app, webhook_auth, 'participant-join', 'agent-leg')
    assert CallLeg.query.filter_by(leg_type='backup').count() == 1
    assert CallLeg.query.filter_by(leg_type='human_agent').count() == 1

    # Once the agent's line has left, its join delivered again opens nothing.
    leg = CallLeg.query.filter_by(leg_type='human_agent').one()
    leg.end_leg(reason='transferred')
    db.session.commit()
    _event(offer_app, webhook_auth, 'participant-join', 'agent-leg')
    assert CallLeg.query.filter_by(leg_type='human_agent').count() == 1


def test_the_handling_agents_leg_is_not_closed_by_its_leave(offer_app, webhook_auth):
    # A transfer keeps it open until the offer goes out (call_transfer).
    _conference(offer_app)
    _member(offer_app, 'agent-leg', offer_app.dana)
    _event(offer_app, webhook_auth, 'participant-join', 'agent-leg')
    _event(offer_app, webhook_auth, 'participant-leave', 'agent-leg')
    db.session.expire_all()
    leg = CallLeg.query.filter_by(leg_type='human_agent').one()
    assert leg.ended_at is None and leg.status == 'active'


# -- conference control acts on its own members -------------------------------

def test_mute_acts_only_on_a_member_of_the_named_conference(offer_app, monkeypatch):
    muted = []

    class SignalWire:
        def mute_participant(self, *args):
            muted.append(args)

    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'SignalWireAPI', SignalWire)
    _conference(offer_app)
    ws = offer_app.call.workspace_id
    other = Conference(conference_name='interaction-other', conference_type='interaction', status='active',
                       call_id='other', workspace_id=ws)
    db.session.add(other)
    db.session.flush()
    db.session.add(ConferenceParticipant(conference_id=other.id, participant_type='customer', participant_id='x',
                                         call_sid='other-leg', status='active', workspace_id=ws))
    # Dana is the agent in CONF, which lets her control it, not 'other'.
    db.session.add(ConferenceParticipant(conference_id=Conference.get_by_name(CONF).id, participant_type='agent',
                                         participant_id=str(offer_app.dana.id), call_sid='agent-leg',
                                         status='active', workspace_id=ws))
    db.session.commit()
    resp = offer_app.app.test_client().post(
        f'/api/conferences/{CONF}/mute/other-leg', json={'muted': True},
        headers={'Authorization': f"Bearer {generate_tokens(offer_app.dana.id)['access_token']}"})
    assert resp.status_code == 404
    assert muted == []
    assert ConferenceParticipant.query.filter_by(call_sid='other-leg').one().is_muted is False


def test_an_interaction_conferences_events_are_handled_one_at_a_time(offer_app, webhook_auth, monkeypatch):
    # Each holds the conference's lock while it is handled: a new run's
    # first events arrive together, and each retires the last run's people.
    import app.api.conferences as conferences
    held = []
    handle = conferences._conference_status

    def spy(name):
        held.append(offer_app.redis.get(f'conference_lock:{CONF}'))
        return handle(name)
    monkeypatch.setattr(conferences, '_conference_status', spy)
    _conference(offer_app)
    _event(offer_app, webhook_auth, 'participant-join', SID)
    assert held and held[0] is not None
    assert offer_app.redis.get(f'conference_lock:{CONF}') is None   # released


def test_an_event_is_still_handled_when_its_lock_cannot_be_taken(offer_app, webhook_auth, monkeypatch):
    # Redis unreachable for the lock: the bookkeeping in the database goes on.
    real_set = offer_app.redis.set

    def set_(key, *args, **kwargs):
        if key.startswith('conference_lock:'):
            raise ConnectionError('redis down')
        return real_set(key, *args, **kwargs)
    monkeypatch.setattr(offer_app.redis, 'set', set_)
    _conference(offer_app)
    assert _event(offer_app, webhook_auth, 'participant-join', SID).status_code == 200
    assert _participant(SID).status == 'active'
