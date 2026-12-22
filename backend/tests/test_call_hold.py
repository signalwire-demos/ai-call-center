"""Hold: music on the caller's leg while the agent's browser is silent.

SignalWire has no hold command for a call leg (calling.hold is answered 200
and ignored; only AI calls have calling.ai_hold), so hold plays the bundled
music to the caller on a loop with calling.play and stops it with
calling.play.stop. The agent's browser stops sending and receiving audio
before it asks, which is why only the agent on the call may hold it.
"""
import base64
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, HandlingSegment, Transcription, User, Workspace
from app.utils.jwt_utils import generate_tokens

from test_coach_sidecar import FakeRedis


@pytest.fixture()
def hold_app(monkeypatch):
    redis = FakeRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: 'https://host.example')
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url + '?signed=1')

    sent = []

    class FakeAPI:
        fail_play = False
        fail_stop = False

        def play_hold(self, call_id, *, control_id, prompt, music_url, music_repeats=3, status_url=None):
            if FakeAPI.fail_play:
                raise RuntimeError('SignalWire said no')
            sent.append(SimpleNamespace(command='play', call_id=call_id, control_id=control_id, prompt=prompt,
                                        music_url=music_url, music_repeats=music_repeats, status_url=status_url))
            return {'id': call_id}

        def stop_play(self, call_id, control_id):
            if FakeAPI.fail_stop:
                raise RuntimeError('SignalWire said no')
            sent.append(SimpleNamespace(command='stop', call_id=call_id, control_id=control_id))
            return {'id': call_id}

    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: FakeAPI())
    events = []
    import app.api.call_control as call_control
    # call_control holds its own reference to get_redis_client: unpatched,
    # the return-to-queue tests enqueued into (and set agent statuses in)
    # the real Redis of the container the suite runs in.
    monkeypatch.setattr(call_control, 'get_redis_client', lambda: redis)
    monkeypatch.setattr(call_control, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((call_id, event_type, data)))
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((call_id, event_type, data)))

    monkeypatch.delenv('INTERNAL_AUTH_USER', raising=False)
    monkeypatch.delenv('INTERNAL_AUTH_PASSWORD', raising=False)
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'svc')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'svc-secret')
    monkeypatch.delenv('WEBHOOK_AUTH_REQUIRED', raising=False)

    from app.api import webhooks_bp
    from app.api.call_control import call_control_bp
    from flask_jwt_extended import JWTManager
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='hold-test-secret', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='hold-test-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(call_control_bp, url_prefix='/api/call-control')
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Hold WS')
        db.session.add(ws)
        db.session.flush()
        agent = User(workspace_id=ws.id, email='dana@example.test', password_hash='x', name='Dana', role='agent')
        other = User(workspace_id=ws.id, email='kim@example.test', password_hash='x', name='Kim', role='agent')
        boss = User(workspace_id=ws.id, email='sam@example.test', password_hash='x', name='Sam', role='admin')
        db.session.add_all([agent, other, boss])
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=agent.id, assigned_agent_id=agent.id,
                    signalwire_call_sid='caller-leg-1', destination='+15555550200',
                    destination_type='phone', direction='inbound', handler_type='human', status='active')
        db.session.add(call)
        db.session.flush()
        db.session.add(HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human',
                                       agent_id=agent.id, started_at=datetime.utcnow() - timedelta(minutes=2)))
        db.session.commit()
        client = app.test_client()

        def as_user(user):
            return {'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"}

        def post(action, user=None):
            return client.post(f'/api/call-control/{call.id}/{action}', headers=as_user(user or agent))

        def status(control_id, state, call_id='caller-leg-1'):
            token = base64.b64encode(b'svc:svc-secret').decode()
            return client.post('/api/webhooks/play-status', json={
                'event_type': 'calling.call.play',
                'params': {'control_id': control_id, 'call_id': call_id, 'state': state},
            }, headers={'Authorization': f'Basic {token}'})

        yield SimpleNamespace(client=client, call=call, agent=agent, other=other, boss=boss, as_user=as_user,
                              post=post, status=status, sent=sent, events=events, redis=redis, api=FakeAPI)
        FakeAPI.fail_play = FakeAPI.fail_stop = False
        db.session.remove()
        db.drop_all()


def _segments(env):
    return [(s.segment_type, s.ended_at is None)
            for s in HandlingSegment.query.filter_by(call_id=env.call.id).order_by(HandlingSegment.id)]


def _notes(env):
    return [(t.speaker, t.transcript) for t in
            Transcription.query.filter_by(call_id=env.call.id).order_by(Transcription.sequence_number)]


def test_hold_loops_music_on_the_callers_leg(hold_app):
    resp = hold_app.post('hold')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['on_hold'] is True and body['by'] == 'Dana'
    [play] = hold_app.sent
    # The caller's own leg from the call record, with a control_id to stop it
    # by and a status_url (the only proof a play ran).
    assert play.command == 'play' and play.call_id == 'caller-leg-1'
    assert play.control_id.startswith('hold-')
    assert play.music_url == 'https://host.example/api/queues/hold-music'
    assert play.status_url == 'https://host.example/api/webhooks/play-status?signed=1'
    assert hold_app.events[-1][1:] == ('hold', {'action': 'hold', 'agent': 'Dana'})


def test_the_play_loops_forever_until_stopped():
    from unittest.mock import patch
    from app.services.signalwire_api import SignalWireAPI
    api = SignalWireAPI.__new__(SignalWireAPI)
    with patch.object(SignalWireAPI, '_call_command', return_value={}) as command:
        api.play_hold('leg', control_id='hold-1', prompt='Hold on', music_url='https://m/x.wav', music_repeats=2)
        api.stop_play('leg', 'hold-1')
    (_, verb, params), _ = command.call_args_list[0]
    assert verb == 'calling.play' and params['loop'] == 0 and params['control_id'] == 'hold-1'
    assert params['direction'] == 'listen'
    assert [item['type'] for item in params['play']] == ['tts', 'audio', 'audio']
    assert command.call_args_list[1].args == ('leg', 'calling.play.stop', {'control_id': 'hold-1'})


def test_resume_stops_that_play(hold_app):
    control_id = hold_app.post('hold') and hold_app.sent[0].control_id
    resp = hold_app.post('unhold')
    assert resp.status_code == 200 and resp.get_json()['on_hold'] is False
    assert hold_app.sent[-1].command == 'stop' and hold_app.sent[-1].control_id == control_id
    assert hold_app.events[-1][2]['action'] == 'unhold'
    assert hold_app.client.get(f'/api/call-control/{hold_app.call.id}/hold',
                               headers=hold_app.as_user(hold_app.agent)).get_json()['on_hold'] is False


def test_holding_twice_plays_once(hold_app):
    hold_app.post('hold')
    resp = hold_app.post('hold')
    assert resp.status_code == 200 and resp.get_json()['on_hold'] is True
    assert [s.command for s in hold_app.sent] == ['play']
    assert [n[0] for n in _notes(hold_app)] == ['hold']


def test_a_refused_play_leaves_the_call_off_hold(hold_app):
    hold_app.api.fail_play = True
    resp = hold_app.post('hold')
    # Said outright, so the page gives the agent their voice back: a 502 on
    # its own may be a proxy's, with the music playing (lib/holdFailure).
    assert resp.status_code == 502 and resp.get_json()['on_hold'] is False
    hold_app.api.fail_play = False
    assert hold_app.client.get(f'/api/call-control/{hold_app.call.id}/hold',
                               headers=hold_app.as_user(hold_app.agent)).get_json()['on_hold'] is False
    assert _notes(hold_app) == [] and _segments(hold_app) == [('human', True)]
    # ...and a retry plays (after the stop sent in case the first one ran).
    assert hold_app.post('hold').status_code == 200
    assert [s.command for s in hold_app.sent] == ['stop', 'play']


def test_a_refused_stop_keeps_the_call_on_hold(hold_app):
    hold_app.post('hold')
    hold_app.api.fail_stop = True
    assert hold_app.post('unhold').status_code == 502
    assert hold_app.client.get(f'/api/call-control/{hold_app.call.id}/hold',
                               headers=hold_app.as_user(hold_app.agent)).get_json()['on_hold'] is True


def test_only_the_agent_on_the_call_can_hold_it(hold_app):
    # A supervisor's hold would play music over a live agent.
    assert hold_app.post('hold', user=hold_app.boss).status_code == 403
    assert hold_app.post('hold', user=hold_app.other).status_code == 403
    assert hold_app.sent == []


def test_a_supervisor_can_end_a_hold(hold_app):
    hold_app.post('hold')
    assert hold_app.post('unhold', user=hold_app.other).status_code == 403
    assert hold_app.post('unhold', user=hold_app.boss).status_code == 200
    assert hold_app.sent[-1].command == 'stop'


def test_an_ai_call_or_an_ended_call_is_not_held(hold_app):
    hold_app.call.handler_type = 'ai'
    db.session.commit()
    assert hold_app.post('hold').status_code == 409
    hold_app.call.handler_type = 'human'
    hold_app.call.ended_at = datetime.utcnow()
    db.session.commit()
    assert hold_app.post('hold').status_code == 409
    assert hold_app.sent == []


def test_resuming_a_call_not_on_hold_is_fine(hold_app):
    resp = hold_app.post('unhold')
    assert resp.status_code == 200 and resp.get_json()['on_hold'] is False
    assert hold_app.sent == [] and _notes(hold_app) == []


def test_hold_time_is_not_talk_time(hold_app):
    hold_app.post('hold')
    assert _segments(hold_app) == [('human', False), ('hold', True)]
    hold_app.post('unhold')
    assert _segments(hold_app) == [('human', False), ('hold', False), ('human', True)]


def test_the_transcript_marks_hold_and_resume(hold_app):
    from app.services.call_hold import HOLD_PROMPT
    hold_app.post('hold')
    hold_app.post('unhold')
    assert _notes(hold_app) == [('hold', HOLD_PROMPT), ('unhold', 'Back from hold')]


def test_the_status_webhook_reports_music_once(hold_app):
    hold_app.post('hold')
    control_id = hold_app.sent[0].control_id
    hold_app.events.clear()
    hold_app.status(control_id, 'playing')
    hold_app.status(control_id, 'playing')          # the next pass of the loop
    hold_app.status(control_id, 'finished')         # the stop
    assert [e[2]['action'] for e in hold_app.events] == ['music_playing']
    hold_app.status(control_id, 'error')
    assert hold_app.events[-1][2] == {'action': 'music_error'}


def test_a_lost_reply_is_stopped_before_the_hold_is_dropped(hold_app):
    # SignalWire may have started the loop even though its reply never
    # arrived: stop it before forgetting the only control_id that can.
    hold_app.api.fail_play = True
    assert hold_app.post('hold').status_code == 502
    assert [s.command for s in hold_app.sent] == ['stop']
    assert hold_app.redis.get(f'call_hold:{hold_app.call.id}') is None


def test_an_unstoppable_play_keeps_the_call_on_hold(hold_app):
    hold_app.api.fail_play = hold_app.api.fail_stop = True
    resp = hold_app.post('hold')
    # The agent's browser keeps its side silent on this answer.
    assert resp.status_code == 502 and resp.get_json()['on_hold'] is True
    hold_app.api.fail_play = hold_app.api.fail_stop = False
    assert hold_app.post('unhold').status_code == 200
    assert hold_app.sent[-1].command == 'stop'
    assert hold_app.redis.get(f'call_hold:{hold_app.call.id}') is None


def test_a_resume_cannot_land_between_the_hold_and_its_music(hold_app, monkeypatch):
    """A Resume landing after the hold's record and before its music stopped
    nothing and dropped the record; the music then looped with no control_id
    left to stop it. Starting and ending a hold take turns."""
    from app.services import call_hold
    monkeypatch.setattr(call_hold, 'LOCK_WAIT_SECONDS', 0.1)
    outcome = {}
    play = hold_app.api.play_hold

    def play_with_a_resume_racing(self, call_id, **kw):
        try:
            call_hold.resume(hold_app.call)
            outcome['resume'] = 'went through'
        except call_hold.HoldUnavailable:
            outcome['resume'] = 'refused'
        return play(self, call_id, **kw)
    monkeypatch.setattr(hold_app.api, 'play_hold', play_with_a_resume_racing)

    state, started = call_hold.place_on_hold(hold_app.call, hold_app.agent)

    assert started and outcome['resume'] == 'refused'
    assert call_hold.hold_state(hold_app.call)['control_id'] == state['control_id']
    assert [c.command for c in hold_app.sent] == ['play']
    # Once it has started, Resume stops it.
    assert call_hold.resume(hold_app.call)['control_id'] == state['control_id']
    assert [c.command for c in hold_app.sent] == ['play', 'stop']


def test_a_hold_that_cannot_start_says_nothing_plays(hold_app, monkeypatch):
    from app.services import call_hold
    monkeypatch.setattr(call_hold, 'LOCK_WAIT_SECONDS', 0.1)
    hold_app.redis.set(call_hold.lock_key(hold_app.call.id), 'someone-else')
    resp = hold_app.post('hold')
    assert resp.status_code == 503 and resp.get_json()['on_hold'] is False
    assert hold_app.sent == []


def test_resume_refuses_when_the_hold_cannot_be_read(hold_app, monkeypatch):
    hold_app.post('hold')

    def broken(_key):
        raise ConnectionError('redis down')
    monkeypatch.setattr(hold_app.redis, 'get', broken)
    resp = hold_app.post('unhold')
    # Not knowing is not "not on hold": the music may still be playing.
    assert resp.status_code == 503 and resp.get_json()['on_hold'] is True
    assert [s.command for s in hold_app.sent] == ['play']


def test_returning_a_held_call_stops_the_music_and_drops_the_hold(hold_app, monkeypatch):
    import app.api.call_control as call_control
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(call_control, 'socketio', SimpleNamespace(emit=lambda *a, **k: None))
    monkeypatch.setattr(cc_sio, 'emit_call_update', lambda *a, **k: None)
    hold_app.call.conference_name = 'interaction-caller-leg-1'
    hold_app.call.queue_id = 'support'
    db.session.commit()
    hold_app.post('hold')
    control_id = hold_app.sent[0].control_id
    resp = hold_app.client.post(f'/api/call-control/{hold_app.call.id}/return-to-queue',
                                json={'reason': 'cannot-resolve'}, headers=hold_app.as_user(hold_app.agent))
    assert resp.status_code == 200
    assert hold_app.sent[-1].command == 'stop' and hold_app.sent[-1].control_id == control_id
    # The next agent doesn't inherit it.
    assert hold_app.redis.get(f'call_hold:{hold_app.call.id}') is None


def test_a_return_that_cannot_stop_the_music_does_not_go_ahead(hold_app):
    hold_app.call.conference_name = 'interaction-caller-leg-1'
    hold_app.call.queue_id = 'support'
    db.session.commit()
    hold_app.post('hold')
    hold_app.api.fail_stop = True
    resp = hold_app.client.post(f'/api/call-control/{hold_app.call.id}/return-to-queue',
                                json={'reason': 'cannot-resolve'}, headers=hold_app.as_user(hold_app.agent))
    assert resp.status_code == 502
    # Nothing moved, and the hold can still be ended.
    assert Call.query.get(hold_app.call.id).status == 'active'
    assert hold_app.redis.get(f'call_hold:{hold_app.call.id}') is not None


def test_an_uncertain_hold_still_counts_as_hold_time(hold_app):
    hold_app.api.fail_play = hold_app.api.fail_stop = True
    hold_app.post('hold')
    assert _segments(hold_app) == [('human', False), ('hold', True)]
    hold_app.api.fail_play = hold_app.api.fail_stop = False
    hold_app.post('unhold')
    assert _segments(hold_app) == [('human', False), ('hold', False), ('human', True)]
