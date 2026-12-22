"""On-demand recording (the Record button).

/api/calling/calls answers 200 for anything on a live call, a malformed
command included, so the reply proves nothing. These tests pin the
documented calling.record shape (control_id, the record.audio wrapper), the
audio defaults that end a recording on silence or '#' switched off, and the
record-status webhook as the proof a recording ran.
"""
import base64
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, User, Workspace
from app.utils.jwt_utils import generate_tokens

from test_coach_sidecar import FakeRedis


@pytest.fixture()
def rec_app(monkeypatch):
    redis = FakeRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.api.call_control as call_control
    monkeypatch.setattr(call_control, 'get_redis_client', lambda: redis)
    monkeypatch.setattr(call_control, 'get_base_url', lambda **_k: 'https://host.example')
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url + '?signed=1')

    sent = []

    class FakeAPI:
        fail_start = False
        fail_stop = False

        def play_tts(self, call_id, text, *, control_id, direction='listen', status_url=None, voice=None):
            sent.append(('say', control_id, text, voice))

        def start_recording(self, call_id, *, control_id, status_url=None, stereo=True, direction='both'):
            if FakeAPI.fail_start:
                raise RuntimeError('timed out')
            sent.append(('record', control_id, status_url))
            return {}

        def stop_recording(self, call_id, control_id):
            if FakeAPI.fail_stop:
                raise RuntimeError('timed out')
            sent.append(('stop', control_id, None))
            return {}

    monkeypatch.setattr(call_control, 'get_signalwire_api', lambda: FakeAPI())
    events = []
    monkeypatch.setattr(call_control, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((event_type, data)))
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((event_type, data)))
    monkeypatch.setattr(cc_sio, 'emit_call_update', lambda *a, **k: None)
    import app as app_pkg
    emits = []
    monkeypatch.setattr(app_pkg.socketio, 'emit', lambda event, data=None, **k: emits.append((event, data)))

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
        JWT_SECRET_KEY='record-test-secret-32-bytes-long!!', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='record-test-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(call_control_bp, url_prefix='/api/call-control')
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Record WS')
        db.session.add(ws)
        db.session.flush()
        agent = User(workspace_id=ws.id, email='dana@example.test', password_hash='x', name='Dana', role='agent')
        db.session.add(agent)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=agent.id, assigned_agent_id=agent.id,
                    signalwire_call_sid='caller-leg-1', destination='+15555550200',
                    destination_type='phone', direction='inbound', handler_type='human', status='active')
        db.session.add(call)
        db.session.commit()
        client = app.test_client()
        headers = {'Authorization': f"Bearer {generate_tokens(agent.id)['access_token']}"}

        def post(action):
            return client.post(f'/api/call-control/{call.id}/record/{action}', headers=headers)

        def status(control_id, state, **extra):
            token = base64.b64encode(b'svc:svc-secret').decode()
            return client.post('/api/webhooks/record-status', json={
                'event_type': 'calling.call.record',
                'params': {'control_id': control_id, 'call_id': 'caller-leg-1', 'state': state, **extra},
            }, headers={'Authorization': f'Basic {token}'})

        yield SimpleNamespace(client=client, call=call, post=post, status=status, sent=sent, events=events,
                              redis=redis, api=FakeAPI, headers=headers, emits=emits)
        FakeAPI.fail_start = FakeAPI.fail_stop = False
        db.session.remove()
        db.drop_all()


def test_the_documented_record_shape():
    from unittest.mock import patch
    from app.services.signalwire_api import SignalWireAPI
    api = SignalWireAPI.__new__(SignalWireAPI)
    with patch.object(SignalWireAPI, '_call_command', return_value={}) as command:
        api.start_recording('leg', control_id='rec-1', status_url='https://h/s')
        api.stop_recording('leg', 'rec-1')
    (_, verb, params), _ = command.call_args_list[0]
    assert verb == 'calling.record' and params['control_id'] == 'rec-1' and params['status_url'] == 'https://h/s'
    audio = params['record']['audio']
    assert audio['direction'] == 'both' and audio['stereo'] is True
    # A call recording, not a voicemail: no stopping on silence or '#'.
    assert audio['end_silence_timeout'] == 0 and audio['initial_timeout'] == 0 and audio['terminators'] == ''
    assert command.call_args_list[1].args == ('leg', 'calling.record.stop', {'control_id': 'rec-1'})


def test_record_starts_with_a_control_id_and_a_status_url(rec_app):
    resp = rec_app.post('start')
    assert resp.status_code == 200
    control_id = resp.get_json()['control_id']
    assert control_id.startswith('rec-')
    # The consent notice first (on by default), then the recording.
    assert [s[0] for s in rec_app.sent] == ['say', 'record']
    assert rec_app.sent[1] == ('record', control_id, 'https://host.example/api/webhooks/record-status?signed=1')
    assert rec_app.client.get(f'/api/call-control/{rec_app.call.id}/record/status',
                              headers=rec_app.headers).get_json()['active'] is True


@pytest.mark.parametrize('call_language, contact_language, text_start, voice', [
    (None, None, 'This call may be recorded', None),
    ('es-ES', None, 'Esta llamada puede ser grabada', 'amazon.Lucia:standard:es-ES'),
    (None, 'fr-FR', 'Cet appel peut', 'amazon.Lea:standard:fr-FR'),
    # The language this call is in wins over the contact's.
    ('en-US', 'es-ES', 'This call may be recorded', None),
    # A language we have no notice for falls back to English.
    ('de-DE', None, 'This call may be recorded', None),
])
def test_the_consent_notice_is_in_the_callers_language(rec_app, call_language, contact_language,
                                                         text_start, voice):
    from app.models import Contact
    call = db.session.get(Call, rec_app.call.id)
    call.caller_language = call_language
    if contact_language:
        contact = Contact(workspace_id=call.workspace_id, phone='+15555550100',
                          preferred_language=contact_language)
        db.session.add(contact)
        db.session.flush()
        call.contact_id = contact.id
    db.session.commit()
    rec_app.post('start')
    say = rec_app.sent[0]
    assert say[0] == 'say' and say[2].startswith(text_start) and say[3] == voice


def test_a_spanish_notice_set_by_the_install_is_used(rec_app):
    from app.models.system_config import SystemConfig
    db.session.add(SystemConfig(key='recording.consent_message.es', value='Grabamos esta llamada.'))
    call = db.session.get(Call, rec_app.call.id)
    call.caller_language = 'es-MX'
    db.session.commit()
    rec_app.post('start')
    assert rec_app.sent[0][2] == 'Grabamos esta llamada.'


def test_no_consent_notice_when_it_is_off(rec_app):
    from app.models.system_config import SystemConfig
    db.session.add(SystemConfig(key='recording.consent_enabled', value='false'))
    db.session.commit()
    rec_app.post('start')
    assert [s[0] for s in rec_app.sent] == ['record']


def test_a_second_start_does_not_start_a_second_recording(rec_app):
    first = rec_app.post('start').get_json()['control_id']
    assert rec_app.post('start').get_json()['control_id'] == first
    assert [s[0] for s in rec_app.sent].count('record') == 1


def test_stop_stops_that_recording(rec_app):
    control_id = rec_app.post('start').get_json()['control_id']
    assert rec_app.post('stop').status_code == 200
    assert rec_app.sent[-1] == ('stop', control_id, None)
    assert rec_app.redis.get(f'recording:{rec_app.call.id}') is None
    # Nothing to stop: fine, and nothing sent.
    assert rec_app.post('stop').get_json()['recording'] is False
    assert [s[0] for s in rec_app.sent].count('stop') == 1


def test_a_lost_reply_is_stopped_before_it_is_forgotten(rec_app):
    rec_app.api.fail_start = True
    assert rec_app.post('start').status_code == 502
    assert rec_app.sent[-1][0] == 'stop'
    assert rec_app.redis.get(f'recording:{rec_app.call.id}') is None


def test_an_unstoppable_start_is_kept_so_stop_can_end_it(rec_app):
    rec_app.api.fail_start = rec_app.api.fail_stop = True
    resp = rec_app.post('start')
    assert resp.status_code == 502 and resp.get_json()['recording'] is True
    assert rec_app.redis.get(f'recording:{rec_app.call.id}') is not None


def test_the_webhook_is_the_proof(rec_app):
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.events.clear()
    rec_app.status(control_id, 'recording')
    rec_app.status(control_id, 'finished', url='https://files.example/rec.mp3')
    assert [e[1]['action'] for e in rec_app.events] == ['recording', 'saved']
    assert Call.query.get(rec_app.call.id).recording_url == 'https://files.example/rec.mp3'
    # Over: the button's state goes with it.
    assert rec_app.redis.get(f'recording:{rec_app.call.id}') is None


def test_a_failed_recording_says_so(rec_app):
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.status(control_id, 'no_input')
    assert rec_app.events[-1] == ('record', {'action': 'error', 'state': 'no_input'})


def test_the_whole_call_recording_is_not_replaced(rec_app):
    rec_app.call.recording_url = 'https://files.example/whole-call.mp3'
    db.session.commit()
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.status(control_id, 'finished', url='https://files.example/part.mp3')
    assert Call.query.get(rec_app.call.id).recording_url == 'https://files.example/whole-call.mp3'


def _clip_urls(rec_app):
    return [c['url'] for c in (Call.query.get(rec_app.call.id).recording_clips or [])]


def test_a_clip_made_after_the_whole_call_recording_is_kept(rec_app):
    # Kept as a clip even though recording_url already holds the whole call.
    rec_app.call.recording_url = 'https://files.example/whole-call.mp3'
    db.session.commit()
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.status(control_id, 'finished', url='https://files.example/part.mp3')
    assert _clip_urls(rec_app) == ['https://files.example/part.mp3']


def test_every_clip_on_a_call_is_kept(rec_app):
    for n in (1, 2):
        control_id = rec_app.post('start').get_json()['control_id']
        rec_app.status(control_id, 'finished', url=f'https://files.example/clip-{n}.mp3')
        rec_app.post('stop')
    assert _clip_urls(rec_app) == ['https://files.example/clip-1.mp3', 'https://files.example/clip-2.mp3']


def test_the_whole_call_recording_replaces_a_clip_that_came_first(rec_app, monkeypatch):
    import app.services.callcenter_socketio as callcenter_socketio
    from app.api.webhooks import _process_utterance_event
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.status(control_id, 'finished', url='https://files.example/early-clip.mp3')
    updates = []
    monkeypatch.setattr(callcenter_socketio, 'emit_call_update', lambda call: updates.append(call))

    _process_utterance_event({'call_info': {'call_id': 'caller-leg-1'},
                              'channel_data': {'SWMLVars': {'record_call_url': 'https://files.example/whole.mp3'}}},
                             source='transcription')

    call = Call.query.get(rec_app.call.id)
    assert call.recording_url == 'https://files.example/whole.mp3'
    assert _clip_urls(rec_app) == ['https://files.example/early-clip.mp3']
    # An open view playing the clip hears about it.
    assert [c.recording_url for c in updates] == ['https://files.example/whole.mp3']


def test_start_and_stop_never_overlap(rec_app):
    # Another tab's Start or Stop is mid-flight: this one waits its turn.
    rec_app.redis.set(f'recording:lock:{rec_app.call.id}', 'other-request')
    assert rec_app.post('start').status_code == 409
    assert rec_app.post('stop').status_code == 409
    assert rec_app.sent == []
    rec_app.redis.delete(f'recording:lock:{rec_app.call.id}')
    assert rec_app.post('start').status_code == 200
    # ...and the lock is released after each.
    assert rec_app.redis.get(f'recording:lock:{rec_app.call.id}') is None


def test_a_late_webhook_never_clears_a_newer_recording(rec_app):
    old = rec_app.post('start').get_json()['control_id']
    rec_app.post('stop')
    new = rec_app.post('start').get_json()['control_id']
    rec_app.emits.clear()
    rec_app.status(old, 'finished', url='https://files.example/old.mp3')
    assert rec_app.redis.get(f'recording:{rec_app.call.id}') == new
    # ...nor flips the button while the newer one records.
    assert [e for e in rec_app.emits if e[0] == 'recording_status'] == []
    # Its file is still kept.
    assert Call.query.get(rec_app.call.id).recording_url == 'https://files.example/old.mp3'


def test_the_record_button_hears_how_it_ended(rec_app):
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.status(control_id, 'error')
    assert ('recording_status', {'call_sid': 'caller-leg-1', 'status': 'failed'}) in rec_app.emits


def test_stop_tells_every_open_view(rec_app):
    control_id = rec_app.post('start').get_json()['control_id']
    rec_app.post('stop')
    assert ('recording_status', {'call_sid': 'caller-leg-1', 'status': 'stopped'}) in rec_app.emits
    rec_app.emits.clear()
    # The webhook that follows doesn't repeat it.
    rec_app.status(control_id, 'finished', url='https://files.example/rec.mp3')
    assert [e for e in rec_app.emits if e[0] == 'recording_status'] == []



def test_an_utterance_delivered_twice_is_stored_once(rec_app):
    # A retried event carries the same utterance id.
    from app.api.webhooks import _process_utterance_event
    from app.models import Transcription
    event = {'call_info': {'call_id': 'caller-leg-1'}, 'channel_data': {'call_id': 'caller-leg-1'},
             'utterance': {'utterance_id': 'utt-0001', 'content': 'I need help with my order.',
                           'role': 'remote-caller', 'lang': 'en-US', 'confidence': 0.9}}

    first = _process_utterance_event(event, source='transcription')
    second = _process_utterance_event(event, source='transcription')

    assert second == (True, 'duplicate') and first != second
    assert Transcription.query.filter_by(call_id=rec_app.call.id).count() == 1
