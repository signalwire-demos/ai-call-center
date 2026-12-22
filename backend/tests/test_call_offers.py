"""The life of an offer (the incoming-call banner).

An offer is withdrawn from every tab once the call is answered elsewhere or
ends, so a stale banner's Answer can't join a dead call's conference alone
with the wait music. And an offer expires, so an agent away from their desk
doesn't keep a caller waiting until the watchdog reaps the call.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, CallLeg, User, Workspace
from app.utils.jwt_utils import generate_tokens

from test_call_transfer import XferRedis


@pytest.fixture()
def offer_app(monkeypatch):
    redis = XferRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.api.conferences as conferences
    monkeypatch.setattr(conferences, 'redis_client', redis)
    # The public URL is the operator's .env; these tests must not need one.
    from app.utils import url_utils
    import app.api.queues as queues_api
    for module in (url_utils, conferences, queues_api):
        monkeypatch.setattr(module, 'get_base_url', lambda **_k: 'https://host.example')
    import app as app_pkg
    emits, tasks = [], []
    monkeypatch.setattr(app_pkg.socketio, 'emit', lambda event, data=None, **k: emits.append((event, data, k.get('room'))))
    monkeypatch.setattr(app_pkg.socketio, 'start_background_task', lambda fn, *a: tasks.append((fn, a)))
    sleeps = []
    monkeypatch.setattr(app_pkg.socketio, 'sleep', lambda s: sleeps.append(s))
    enqueued = []
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'enqueue_call', lambda self, **kw: enqueued.append(kw))
    events = []
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((event_type, data)))
    # The Answer moves the caller (calling.transfer) and a reap hangs them up:
    # recorded here, never sent.
    moves, hangups = [], []
    api = SimpleNamespace(transfer_call=lambda sid, dest: moves.append((sid, dest)) or {},
                          end_call=lambda sid: hangups.append(sid) or {})
    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: api)

    from app.api.conferences import conferences_bp
    from flask_jwt_extended import JWTManager
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='offer-test-secret-32-bytes-long!!!', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='offer-test-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(conferences_bp, url_prefix='/api/conferences')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Offer WS')
        db.session.add(ws)
        db.session.flush()
        dana = User(workspace_id=ws.id, email='dana@example.test', password_hash='x', name='Dana', role='agent',
                    signalwire_address='/private/dana')
        kim = User(workspace_id=ws.id, email='kim@example.test', password_hash='x', name='Kim', role='agent',
                   signalwire_address='/private/kim')
        db.session.add_all([dana, kim])
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=dana.id, assigned_agent_id=dana.id,
                    signalwire_call_sid='caller-leg-1', destination='+15555550200', destination_type='phone',
                    direction='inbound', handler_type='human', status='assigned',
                    conference_name='interaction-caller-leg-1', queue_id='support')
        db.session.add(call)
        db.session.commit()
        redis.set(f'agent:{dana.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))
        client = app.test_client()

        def join(user, **extra):
            return client.post('/api/conferences/prepare-join', json={
                'agent_id': user.id, 'conference_name': 'interaction-caller-leg-1', 'call_id': call.id, **extra,
            }, headers={'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"})

        def status_of(user):
            return json.loads(redis.get(f'agent:{user.id}') or '{}').get('status')

        yield SimpleNamespace(call=call, dana=dana, kim=kim, redis=redis, emits=emits, tasks=tasks, sleeps=sleeps,
                              enqueued=enqueued, events=events, join=join, status_of=status_of, app=app,
                              moves=moves, hangups=hangups)
        db.session.remove()
        db.drop_all()


def _offer(env, kind='queue', agent=None):
    """Start an offer's timer (as dispatch does); returns its task."""
    from app.services.call_offers import start_timer
    start_timer(env.call, (agent or env.dana).id, kind=kind)
    return env.tasks[-1]


def _run(task):
    fn, args = task
    fn(*args)
    db.session.expire_all()


def _expire(env, kind='queue', agent=None):
    _run(_offer(env, kind, agent))


def test_every_offer_gets_an_answer_timer(offer_app):
    from app.services.queue_dispatch import emit_call_assignment_to_agent
    emit_call_assignment_to_agent(call=offer_app.call, agent=offer_app.dana,
                                  conference_name='interaction-caller-leg-1', queue_slug='support')
    [(fn, args)] = offer_app.tasks
    assert fn.__name__ == '_expire' and args[4:6] == (offer_app.dana.id, 'queue')


def test_an_unanswered_offer_goes_back_to_the_queue_and_the_agent_on_break(offer_app):
    _expire(offer_app)
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'waiting' and call.assigned_agent_id is None
    assert offer_app.enqueued[-1]['queue_id'] == 'support'
    # Not at their desk: nothing more is offered until they're back.
    assert offer_app.status_of(offer_app.dana) == 'break'
    room = str(offer_app.dana.id)
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'unanswered'}, room) in offer_app.emits
    assert ('agent_status', {'status': 'break', 'user_id': offer_app.dana.id, 'reason': 'missed_offer'},
            room) in offer_app.emits


def test_an_answered_offer_is_left_alone(offer_app):
    offer_app.call.status = 'active'
    db.session.commit()
    _expire(offer_app)
    assert Call.query.get(offer_app.call.id).assigned_agent_id == offer_app.dana.id
    assert offer_app.status_of(offer_app.dana) == 'busy'


def test_clicking_answer_holds_the_offer_open_while_the_line_connects(offer_app):
    task = _offer(offer_app)
    assert offer_app.join(offer_app.dana).status_code == 200
    offer_app.call.status = 'active'          # their line connected during the grace
    db.session.commit()
    _run(task)
    from app.services.call_offers import ANSWERING_GRACE_SECONDS, OFFER_TIMEOUT_SECONDS
    assert offer_app.sleeps == [OFFER_TIMEOUT_SECONDS, ANSWERING_GRACE_SECONDS]
    assert Call.query.get(offer_app.call.id).status == 'active'


def test_a_line_up_through_a_long_briefing_is_given_time_to_join(offer_app):
    # The call goes active at the join, after the briefing; without the
    # allowance a long briefing runs past the grace and the caller is
    # re-queued from under the agent.
    from app.services.call_offers import (
        ANSWERING_GRACE_SECONDS, BRIEFING_ALLOWANCE_SECONDS, OFFER_TIMEOUT_SECONDS, mark_connected,
    )
    task = _offer(offer_app)
    assert offer_app.join(offer_app.dana).status_code == 200
    mark_connected(offer_app.call, offer_app.dana.id)        # their browser's dial answered

    _run(task)

    assert offer_app.sleeps == [OFFER_TIMEOUT_SECONDS, ANSWERING_GRACE_SECONDS, BRIEFING_ALLOWANCE_SECONDS]
    # Still not joined after all that: the line was lost, the caller goes back.
    assert Call.query.get(offer_app.call.id).status == 'waiting'


def test_a_decline_takes_the_banner_down_in_every_tab(offer_app):
    from app.services.queue_dispatch import requeue_declined_offer
    assert requeue_declined_offer(offer_app.call, offer_app.dana.id)
    assert ('call_assignment_withdrawn', {'call_db_id': offer_app.call.id, 'reason': 'declined'},
            str(offer_app.dana.id)) in offer_app.emits
    assert offer_app.status_of(offer_app.dana) == 'available'


def test_answering_an_ended_call_is_refused(offer_app):
    offer_app.call.status = 'completed'
    db.session.commit()
    resp = offer_app.join(offer_app.dana)
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'


def test_answering_a_caller_being_released_is_refused(offer_app):
    offer_app.call.end_reason = 'callback_scheduled'
    db.session.commit()
    resp = offer_app.join(offer_app.dana)
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'
    assert offer_app.moves == []


def test_answering_someone_elses_call_is_refused(offer_app):
    resp = offer_app.join(offer_app.kim)
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'


def _ring(env, user, leg_type='backup'):
    """A backup (or escalation: leg_type 'supervisor') ring waiting on ``user``,
    as request_backup / escalate open it."""
    env.call.status = 'active'
    leg = CallLeg(call_id=env.call.id, leg_type=leg_type, leg_number=2, user_id=user.id,
                  status='connecting', conference_name='interaction-caller-leg-1')
    db.session.add(leg)
    db.session.commit()
    return leg


def _token(env, resp):
    return json.loads(env.redis.get(f"conference_join:{resp.get_json()['token']}"))


def test_a_backup_joins_a_live_call_that_is_not_theirs(offer_app):
    _ring(offer_app, offer_app.kim)
    assert offer_app.join(offer_app.kim, type='backup').status_code == 200


@pytest.mark.parametrize('join_type', ['backup', 'escalation'])
def test_nobody_joins_a_call_as_backup_or_escalation_without_being_rung(offer_app, join_type):
    offer_app.call.status = 'active'
    db.session.commit()
    resp = offer_app.join(offer_app.kim, type=join_type, whisper_mode=True, agent_call_sid='dana-leg')
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'


def test_a_declined_ring_no_longer_lets_them_in(offer_app):
    _ring(offer_app, offer_app.kim).end_leg(reason='declined')
    db.session.commit()
    resp = offer_app.join(offer_app.kim, type='backup')
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'


def test_an_escalation_joins_with_the_whisper_its_ring_was_given(offer_app):
    from app.services import call_offers
    ring = _ring(offer_app, offer_app.kim, 'supervisor')
    call_offers.note_join_shape(ring.id, whisper_mode=True, agent_call_sid='dana-leg')
    resp = offer_app.join(offer_app.kim, type='escalation')
    assert resp.status_code == 200
    token = _token(offer_app, resp)
    assert (token['type'], token['whisper_mode'], token['agent_call_sid']) == ('escalation', True, 'dana-leg')


def test_the_page_cannot_turn_an_escalation_into_a_coach_join(offer_app):
    from app.services import call_offers
    ring = _ring(offer_app, offer_app.kim, 'supervisor')
    call_offers.note_join_shape(ring.id, whisper_mode=False)
    resp = offer_app.join(offer_app.kim, type='escalation', whisper_mode=True, agent_call_sid='victim-leg')
    assert resp.status_code == 200
    token = _token(offer_app, resp)
    assert 'whisper_mode' not in token and 'agent_call_sid' not in token


def test_an_escalation_whose_shape_is_unknown_is_refused(offer_app):
    # Joining as a full participant would let the caller hear a supervisor who
    # was promised a whisper.
    _ring(offer_app, offer_app.kim, 'supervisor')
    resp = offer_app.join(offer_app.kim, type='escalation')
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'


def test_a_join_checked_against_one_call_cannot_name_another_calls_conference(offer_app):
    other = Call(workspace_id=offer_app.call.workspace_id, user_id=offer_app.kim.id,
                 assigned_agent_id=offer_app.kim.id, signalwire_call_sid='caller-leg-2',
                 destination='+15555550201', destination_type='phone', direction='inbound',
                 handler_type='human', status='active', conference_name='interaction-caller-leg-2')
    db.session.add(other)
    db.session.commit()
    resp = offer_app.join(offer_app.dana, conference_name='interaction-caller-leg-2')
    assert resp.status_code == 409 and resp.get_json()['code'] == 'offer_gone'
    assert offer_app.moves == []


def test_an_outbound_conference_is_its_own_agents(offer_app):
    dana, kim = offer_app.dana, offer_app.kim
    assert offer_app.join(kim, conference_name=f'outbound-{dana.id}-1793300000', call_id=None).status_code == 403
    assert offer_app.join(kim, conference_name=f'outbound-{kim.id}-1793300000', call_id=None).status_code == 200


def _on_a_call(env, agent):
    """``agent`` is talking on another call (in another tab, as far as the
    page placing a new one knows)."""
    other = Call(workspace_id=env.call.workspace_id, user_id=agent.id, assigned_agent_id=agent.id,
                 signalwire_call_sid='caller-leg-2', destination='+15555550201', destination_type='phone',
                 direction='inbound', handler_type='human', status='active',
                 conference_name='interaction-caller-leg-2')
    db.session.add(other)
    db.session.commit()
    env.redis.set(f'agent:{agent.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-2'}))
    return other


def test_an_agent_on_a_call_cannot_start_an_outbound_one(offer_app):
    # The page lets a Busy agent call out (Busy can be stale); a second tab
    # doesn't know the first is on a call, and dialed a second customer.
    kim = offer_app.kim
    _on_a_call(offer_app, kim)

    resp = offer_app.join(kim, conference_name=f'outbound-{kim.id}-1793300000', call_id=None)

    assert resp.status_code == 409 and resp.get_json()['code'] == 'on_a_call'


def test_an_agent_on_a_call_cannot_dial_out_from_another_conference(offer_app):
    from app.models import Conference
    kim = offer_app.kim
    _on_a_call(offer_app, kim)
    conf = f'outbound-{kim.id}-1793300000'
    db.session.add(Conference(conference_name=conf, conference_type='interaction', owner_user_id=kim.id,
                              status='active', created_at=datetime.utcnow()))
    db.session.commit()
    client = offer_app.app.test_client()

    resp = client.post(f'/api/conferences/{conf}/dial-out', json={'phone_number': '+15555550300'},
                       headers={'Authorization': f"Bearer {generate_tokens(kim.id)['access_token']}"})

    assert resp.status_code == 409 and resp.get_json()['code'] == 'on_a_call'
    assert Call.query.filter_by(destination='+15555550300').count() == 0


def test_a_join_to_any_other_kind_of_conference_is_refused(offer_app):
    resp = offer_app.join(offer_app.dana, conference_name=f'agent-{offer_app.dana.id}', call_id=None)
    assert resp.status_code == 403


def test_an_unanswered_backup_ring_is_withdrawn(offer_app):
    offer_app.call.status = 'active'
    db.session.add(CallLeg(call_id=offer_app.call.id, leg_type='backup', leg_number=2, user_id=offer_app.kim.id,
                           status='connecting', conference_name='interaction-caller-leg-1'))
    db.session.commit()
    _expire(offer_app, kind='join', agent=offer_app.kim)
    assert CallLeg.query.filter_by(user_id=offer_app.kim.id).one().status == 'completed'
    assert ('call_assignment_withdrawn', {'call_db_id': offer_app.call.id, 'reason': 'unanswered'},
            str(offer_app.kim.id)) in offer_app.emits


def test_an_answered_backup_ring_is_not_withdrawn(offer_app):
    offer_app.call.status = 'active'
    db.session.add(CallLeg(call_id=offer_app.call.id, leg_type='backup', leg_number=2, user_id=offer_app.kim.id,
                           status='connecting', conference_name='interaction-caller-leg-1'))
    db.session.commit()
    task = _offer(offer_app, kind='join', agent=offer_app.kim)
    assert offer_app.join(offer_app.kim, type='backup').status_code == 200
    _run(task)
    assert CallLeg.query.filter_by(user_id=offer_app.kim.id).one().status == 'connecting'


def test_a_requeued_call_is_offered_to_whoever_is_already_free(offer_app, monkeypatch):
    from app.services.queue_dispatch import requeue_declined_offer
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'get_available_agents',
                        lambda self, slug=None: [str(offer_app.dana.id), str(offer_app.kim.id)])
    nudged = []

    def push(self, agent_id):
        if self.has_recently_declined(agent_id, 'caller-leg-1'):
            return      # as the real one: not the call they just declined
        nudged.append(agent_id)
        db.session.execute(db.text("UPDATE calls SET assigned_agent_id = :a, status = 'assigned' WHERE id = :id"),
                           {'a': int(agent_id), 'id': offer_app.call.id})
        db.session.commit()
    monkeypatch.setattr(QueueService, '_push_dispatch_waiting_call', push)
    assert requeue_declined_offer(offer_app.call, offer_app.dana.id)
    # Not the agent who declined; the next free one.
    assert nudged == [str(offer_app.kim.id)]
    assert Call.query.get(offer_app.call.id).assigned_agent_id == offer_app.kim.id


def test_an_earlier_answer_does_not_hold_open_a_later_ring(offer_app):
    first = _ring(offer_app, offer_app.kim)
    _offer(offer_app, kind='join', agent=offer_app.kim)
    assert offer_app.join(offer_app.kim, type='backup').status_code == 200   # answered once
    first.end_leg(reason='hangup')                                            # joined and left
    later = _offer(offer_app, kind='join', agent=offer_app.kim)              # rung again
    db.session.add(CallLeg(call_id=offer_app.call.id, leg_type='backup', leg_number=3, user_id=offer_app.kim.id,
                           status='connecting', conference_name='interaction-caller-leg-1'))
    db.session.commit()
    _run(later)
    assert CallLeg.query.filter_by(user_id=offer_app.kim.id, leg_number=3).one().status == 'completed'


def test_an_earlier_timer_does_not_expire_a_later_offer(offer_app):
    earlier = _offer(offer_app)
    _offer(offer_app)                     # offered again (requeued, re-dispatched)
    _run(earlier)
    assert Call.query.get(offer_app.call.id).assigned_agent_id == offer_app.dana.id
    assert offer_app.status_of(offer_app.dana) == 'busy'

