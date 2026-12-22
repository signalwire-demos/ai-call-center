"""Agent TTS: typed text spoken to the caller.

calling.play needs a control_id, and /api/calling/calls answers 200 for any
command on a live call, a malformed one included. With a control_id the play
runs (status webhooks: playing, finished) and the words land in the caller
leg's transcript. The status webhook is the only proof a play ran, so it
feeds the event stream.
"""
import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, User, WebhookEvent, Workspace
from app.utils.jwt_utils import generate_tokens

from test_coach_sidecar import FakeRedis


@pytest.fixture()
def tts_app(monkeypatch):
    redis = FakeRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.api.call_control as call_control
    monkeypatch.setattr(call_control, 'get_redis_client', lambda: redis)
    monkeypatch.setattr(call_control, 'get_base_url', lambda **_k: 'https://host.example')
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url + '?signed=1')

    plays = []

    class FakeAPI:
        fail = False

        def play_tts(self, call_id, text, *, control_id, direction='listen', status_url=None):
            if FakeAPI.fail:
                raise RuntimeError('SignalWire said no')
            plays.append(SimpleNamespace(call_id=call_id, text=text, control_id=control_id,
                                         direction=direction, status_url=status_url))
            return {'id': call_id}

    monkeypatch.setattr(call_control, 'get_signalwire_api', lambda: FakeAPI())
    events = []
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
    import app.api.ai_control as ai_control
    from app.api.ai_control import ai_control_bp
    monkeypatch.setattr(ai_control.requests, 'post', lambda *a, **k: SimpleNamespace(status_code=200, text='{}'))
    from flask_jwt_extended import JWTManager
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='tts-test-secret', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='tts-test-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(ai_control_bp, url_prefix='/api/ai')
    app.register_blueprint(call_control_bp, url_prefix='/api/call-control')
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='TTS WS')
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
        db.session.commit()
        client = app.test_client()

        def as_user(user):
            return {'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"}

        def status(control_id, state, call_id='caller-leg-1'):
            token = base64.b64encode(b'svc:svc-secret').decode()
            return client.post('/api/webhooks/play-status', json={
                'event_type': 'calling.call.play',
                'params': {'control_id': control_id, 'call_id': call_id, 'state': state},
            }, headers={'Authorization': f'Basic {token}'})

        yield SimpleNamespace(client=client, call=call, agent=agent, other=other, boss=boss, as_user=as_user,
                              plays=plays, events=events, redis=redis, api=FakeAPI, status=status)
        db.session.remove()
        db.drop_all()


def _say(env, text, user=None):
    return env.client.post(f'/api/call-control/{env.call.id}/play', json={'text': text},
                           headers=env.as_user(user or env.agent))


def test_the_agent_speaks_to_the_caller_with_a_control_id_and_a_status_url(tts_app):
    resp = _say(tts_app, '  Your replacement ships today.  ')
    assert resp.status_code == 202
    [play] = tts_app.plays
    # The caller's own leg from the call record, played into their ear.
    assert play.call_id == 'caller-leg-1' and play.direction == 'listen'
    assert play.text == 'Your replacement ships today.'
    # control_id is required by calling.play; without it nothing plays.
    assert play.control_id.startswith('tts-') and play.control_id == resp.get_json()['control_id']
    assert play.status_url == 'https://host.example/api/webhooks/play-status?signed=1'
    assert tts_app.events[-1][1] == 'play' and tts_app.events[-1][2]['state'] == 'sent'


def test_another_agent_cannot_speak_into_the_call(tts_app):
    resp = _say(tts_app, 'Hello', user=tts_app.other)
    assert resp.status_code == 403
    assert tts_app.plays == []


def test_empty_or_long_text_is_refused(tts_app):
    assert _say(tts_app, '   ').status_code == 400
    assert _say(tts_app, 'x' * 501).status_code == 400
    assert tts_app.plays == []


def test_a_refused_play_is_an_error_not_a_success(tts_app):
    tts_app.api.fail = True
    assert _say(tts_app, 'Hello').status_code == 502


def test_the_status_webhook_reports_the_outcome_with_the_text(tts_app):
    control_id = _say(tts_app, 'Your replacement ships today.').get_json()['control_id']
    tts_app.events.clear()
    assert tts_app.status(control_id, 'playing').status_code == 200
    assert tts_app.events == []          # only the outcome reaches the agent
    assert tts_app.status(control_id, 'finished').status_code == 200
    [(call_id, event_type, data)] = tts_app.events
    assert call_id == tts_app.call.id and event_type == 'play'
    assert data['state'] == 'finished' and data['text'] == 'Your replacement ships today.'
    assert WebhookEvent.query.filter_by(event_type='play_status').count() == 2
    assert tts_app.redis.get(f'play_tts:{control_id}') is None


def test_an_error_reaches_the_agent(tts_app):
    control_id = _say(tts_app, 'Hello').get_json()['control_id']
    tts_app.events.clear()
    tts_app.status(control_id, 'error')
    assert tts_app.events[-1][2]['state'] == 'error'


def test_status_for_other_plays_is_ignored(tts_app):
    assert tts_app.status('hold-announcement-1', 'finished').status_code == 200
    assert tts_app.events == []


# ------------------------------------------------------------ typed actions in the transcript

def _notes(env):
    from app.models import Transcription
    return [(t.speaker, t.transcript, (t.keywords or {}).get('by'), (t.keywords or {}).get('by_user_id'))
            for t in Transcription.query.filter_by(call_id=env.call.id).order_by(Transcription.sequence_number)]


def test_a_say_message_is_in_the_transcript_as_typed(tts_app):
    _say(tts_app, 'Your replacement ships today.')
    assert _notes(tts_app) == [('say', 'Your replacement ships today.', 'Dana', tts_app.agent.id)]


def test_a_message_to_the_ai_is_in_the_transcript(tts_app):
    resp = tts_app.client.post('/api/ai/inject-message', json={
        'call_id': 'caller-leg-1', 'message': 'Offer the warranty replacement.',
    }, headers=tts_app.as_user(tts_app.boss))
    assert resp.status_code == 200, resp.get_json()
    assert _notes(tts_app) == [('ai_instruction', 'Offer the warranty replacement.', 'Sam', tts_app.boss.id)]


def test_a_refused_say_leaves_no_note(tts_app):
    tts_app.api.fail = True
    _say(tts_app, 'Hello')
    assert _notes(tts_app) == []
