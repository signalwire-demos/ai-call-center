"""POST /api/conferences/<name>/call-state: a dial-out's state callback.

It can end a call, and every workspace member sees call sids, so it takes
only signed requests, and only for the call placed into the conference in
the path. Otherwise anyone could hang up a colleague's caller.
"""
import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, Workspace
from app.models.user import User
from app.utils.jwt_utils import generate_tokens


def _webhook_auth():
    token = base64.b64encode(b'svc:svc-secret').decode()
    return {'Authorization': f'Basic {token}'}


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.delenv('INTERNAL_AUTH_USER', raising=False)
    monkeypatch.delenv('INTERNAL_AUTH_PASSWORD', raising=False)
    monkeypatch.delenv('WEBHOOK_AUTH_REQUIRED', raising=False)
    monkeypatch.delenv('WEBHOOK_URL_AUTH', raising=False)
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'svc')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'svc-secret')

    from app import socketio
    from app.api import conferences as conferences_api
    import app.services.contact_enrichment as contact_enrichment
    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(socketio, 'emit', lambda *a, **k: None)
    monkeypatch.setattr(conferences_api, 'emit_call_update', lambda call: None)
    monkeypatch.setattr(conferences_api, 'get_base_url', lambda: 'https://cc.example.test')
    monkeypatch.setattr(contact_enrichment, 'finalize_call_memory', lambda call: None)

    dials = []

    class FakeSignalWireAPI:
        from_number = '+15550009999'

        def create_call(self, to, swml_url, status_callback=None):
            dials.append({'to': to, 'swml_url': swml_url, 'status_callback': status_callback})
            return SimpleNamespace(sid='sid-dialed')

    monkeypatch.setattr(signalwire_api, 'SignalWireAPI', FakeSignalWireAPI)

    from flask_jwt_extended import JWTManager
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='call-state-secret', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='call-state-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(conferences_api.conferences_bp, url_prefix='/api/conferences')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='WS')
        db.session.add(ws)
        db.session.flush()
        agent = User(workspace_id=ws.id, email='dana@example.test', password_hash='x',
                     name='Dana', role='agent')
        db.session.add(agent)
        db.session.flush()
        inbound = Call(workspace_id=ws.id, user_id=agent.id, assigned_agent_id=agent.id,
                       signalwire_call_sid='sid-inbound', destination='+15550002222',
                       destination_type='phone', direction='inbound', handler_type='human',
                       status='active', conference_name='interaction-1')
        outbound = Call(workspace_id=ws.id, user_id=agent.id, signalwire_call_sid='sid-outbound',
                        destination='+15550003333', destination_type='phone', direction='outbound',
                        handler_type='human', status='ringing', conference_name='outbound-7')
        db.session.add_all([inbound, outbound])
        db.session.commit()
        yield SimpleNamespace(
            client=app.test_client(), agent=agent, dials=dials,
            inbound_id=inbound.id, outbound_id=outbound.id,
        )


def _status(call_id):
    db.session.expire_all()
    return db.session.get(Call, call_id).status


def test_an_unsigned_state_post_cannot_end_a_call(harness):
    resp = harness.client.post('/api/conferences/anything/call-state',
                               json={'call_id': 'sid-inbound', 'call_state': 'ended'})

    assert resp.status_code == 401
    assert _status(harness.inbound_id) == 'active'


def test_a_state_post_for_another_conferences_call_is_ignored(harness):
    resp = harness.client.post('/api/conferences/outbound-7/call-state',
                               json={'call_id': 'sid-inbound', 'call_state': 'ended'},
                               headers=_webhook_auth())

    assert resp.status_code == 200
    assert _status(harness.inbound_id) == 'active'


def test_a_signed_state_post_still_moves_its_own_call(harness):
    resp = harness.client.post('/api/conferences/outbound-7/call-state',
                               json={'call_id': 'sid-outbound', 'call_state': 'answered'},
                               headers=_webhook_auth())

    assert resp.status_code == 200
    assert _status(harness.outbound_id) == 'active'


def test_the_dial_request_log_carries_no_callback_credentials(monkeypatch, caplog):
    """create_call logs its request and reply; the signed URLs in them must not
    put the webhook password, or a callback token, into the logs."""
    import logging
    import app.services.signalwire_api as signalwire_api

    signed = 'https://svc:svc-secret@cc.example.test/api/conferences/outbound-8/call-state'
    tokened = 'https://cc.example.test/api/conferences/outbound-8/outbound-answer?_wt=tok0123456789'

    class Reply:
        status_code = 200
        text = json.dumps({'call_id': 'sid-dialed', 'url': tokened})

        def json(self):
            return json.loads(self.text)

    monkeypatch.setattr(signalwire_api, '_post', lambda *a, **k: Reply())
    app = Flask(__name__)
    app.config.update(SIGNALWIRE_SPACE='space.example.test', SIGNALWIRE_PROJECT_ID='p',
                      SIGNALWIRE_API_TOKEN='t', SIGNALWIRE_FROM_NUMBER='+15550009999')
    caplog.set_level(logging.INFO, logger='app.services.signalwire_api')
    with app.app_context():
        signalwire_api.SignalWireAPI().create_call('+15550004444', tokened, status_callback=signed)

    assert '/api/conferences/outbound-8/call-state' in caplog.text
    assert 'svc-secret' not in caplog.text
    assert 'tok0123456789' not in caplog.text


def test_a_relay_state_event_moves_the_call(harness):
    """SignalWire's call-state callback puts call_id and call_state under params."""
    resp = harness.client.post('/api/conferences/outbound-7/call-state', json={
        'event_type': 'calling.call.state',
        'params': {'call_id': 'sid-outbound', 'call_state': 'ended', 'end_reason': 'noAnswer'},
    }, headers=_webhook_auth())

    assert resp.status_code == 200
    assert _status(harness.outbound_id) == 'ended'


def test_a_rest_dial_asks_for_state_callbacks_by_their_documented_names(monkeypatch):
    """The dial command takes status_url / status_events; call_state_url is a
    connect-verb field the dial command doesn't document."""
    import app.services.signalwire_api as signalwire_api
    posted = []

    class Reply:
        status_code = 200
        text = '{"call_id": "sid-dialed"}'

        def json(self):
            return json.loads(self.text)

    monkeypatch.setattr(signalwire_api, '_post', lambda url, json=None, **k: posted.append(json) or Reply())
    app = Flask(__name__)
    app.config.update(SIGNALWIRE_SPACE='space.example.test', SIGNALWIRE_PROJECT_ID='p',
                      SIGNALWIRE_API_TOKEN='t', SIGNALWIRE_FROM_NUMBER='+15550009999')
    with app.app_context():
        signalwire_api.SignalWireAPI().create_call('+15550004444', 'https://cc.example.test/answer',
                                                   status_callback='https://cc.example.test/state')

    params = posted[0]['params']
    assert params['status_url'] == 'https://cc.example.test/state'
    assert params['status_events'] == ['created', 'ringing', 'answered', 'ended']
    assert 'call_state_url' not in params and 'call_state_events' not in params


def test_dial_out_hands_signalwire_a_signed_state_url(harness):
    # One call at a time: the harness agent's inbound call is over first.
    db.session.get(Call, harness.inbound_id).status = 'ended'
    db.session.commit()
    token = generate_tokens(harness.agent.id)['access_token']
    resp = harness.client.post('/api/conferences/outbound-8/dial-out',
                               json={'phone_number': '+15550004444'},
                               headers={'Authorization': f'Bearer {token}'})

    assert resp.status_code == 200, resp.get_json()
    callback = harness.dials[-1]['status_callback']
    assert callback.startswith('https://svc:svc-secret@cc.example.test/')
    assert callback.endswith('/api/conferences/outbound-8/call-state')
    answer = harness.dials[-1]['swml_url']
    assert answer.startswith('https://svc:svc-secret@cc.example.test/')
    assert answer.endswith('/api/conferences/outbound-8/outbound-answer')


def test_the_outbound_answer_document_is_served_only_to_signalwire(harness):
    # It carries the signed conference status URL (the webhook login, in the
    # default scheme): anyone could fetch it.
    assert harness.client.post('/api/conferences/outbound-8/outbound-answer').status_code == 401
    resp = harness.client.post('/api/conferences/outbound-8/outbound-answer', headers=_webhook_auth())
    assert resp.status_code == 200
    assert resp.get_json()['sections']['main'][0]['join_conference']['name'] == 'outbound-8'


@pytest.mark.parametrize('path', [
    '/api/conferences/join-conference?conf=interaction-1&agent_id=1',
    '/api/conferences/agent-join-swml?conf=interaction-1',
    '/api/conferences/interaction-1/agent-call-state',
    '/api/conferences/customer-conference?conference=interaction-1',
    '/api/conferences/ai/sales/join',
])
def test_the_unused_unauthenticated_conference_routes_are_gone(harness, path):
    # Nothing linked to them; unauthenticated, some handed out signed URLs and
    # one issued a SignalWire conference join for ids in the request.
    assert harness.client.post(path, json={'call_id': 'sid-inbound', 'call_state': 'answered'}).status_code in (404, 405)


@pytest.mark.parametrize('late', ['answered', 'ringing', 'created'])
def test_a_late_event_does_not_bring_an_ended_call_back(harness, late):
    """Events can arrive out of order: an answered that lands after ended
    left the call active with an end time."""
    def post(state):
        return harness.client.post('/api/conferences/outbound-7/call-state',
                                   json={'call_id': 'sid-outbound', 'call_state': state},
                                   headers=_webhook_auth())
    assert post('ended').status_code == 200
    resp = post(late)
    assert resp.status_code == 200 and resp.get_json()['status'] == 'call_already_ended'
    assert _status(harness.outbound_id) == 'ended'
