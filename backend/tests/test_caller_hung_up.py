"""POST /api/internal/caller-hung-up: the AI hangup hook closes the call.

No call-state webhook comes for an inbound SWML leg, and the post-prompt
leaves a handed-on call alone, so a caller who hangs up while the AI is
handing them on would stay 'ai_active' until the watchdog's 3-hour cap. The
agents forward the ai verb's hangup_hook when it reports the line down.
"""
import base64

import pytest
from flask import Flask

from app import db
from app.api.internal import internal_bp
from app.models import Call, WebhookEvent, Workspace
from app.models.user import User


def _auth(user='svc', pw='svc-secret'):
    token = base64.b64encode(f'{user}:{pw}'.encode()).decode()
    return {'Authorization': f'Basic {token}'}


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.delenv('INTERNAL_AUTH_USER', raising=False)
    monkeypatch.delenv('INTERNAL_AUTH_PASSWORD', raising=False)
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'svc')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'svc-secret')
    monkeypatch.setenv('SECRET_KEY', 'x')
    monkeypatch.setenv('JWT_SECRET_KEY', 'x')

    # reap_call reaches for Redis, SignalWire and caller memory: keep it off
    # the live services.
    hangups = []
    from types import SimpleNamespace
    import app.services.redis_service as redis_service
    import app.services.signalwire_api as signalwire_api
    import app.services.contact_enrichment as contact_enrichment
    from test_coach_sidecar import FakeRedis
    fake_redis = FakeRedis()
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: fake_redis)
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api',
                        lambda: SimpleNamespace(end_call=lambda sid: hangups.append(sid) or {}))
    monkeypatch.setattr(contact_enrichment, 'finalize_call_memory', lambda call: None)

    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(internal_bp, url_prefix='/api/internal')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='WS')
        db.session.add(ws)
        db.session.flush()
        user = User(workspace_id=ws.id, email='a@example.test',
                    password_hash='x', name='A')
        db.session.add(user)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=user.id,
                    signalwire_call_sid='sid-1', from_number='+15550001111',
                    destination='+15550002222', destination_type='phone',
                    direction='inbound', handler_type='ai', status='ai_active')
        db.session.add(call)
        db.session.commit()
        yield SimpleNamespace(app=app, call_id=call.id, hangups=hangups)


def _post(h, body, headers=None):
    # As the agent does: forward the token the backend minted for the call.
    from app.utils.url_utils import call_context_token
    if str(body.get('call_db_id') or '').isdigit() and 'ctk' not in body:
        body = {**body, 'ctk': call_context_token(str(body['call_db_id']))}
    return h.app.test_client().post(
        '/api/internal/caller-hung-up', json=body,
        headers=headers if headers is not None else _auth(),
    )


def _status(h):
    db.session.expire_all()
    return db.session.get(Call, h.call_id).status


def test_requires_internal_auth(harness):
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1'}, headers={})
    assert resp.status_code == 401
    assert _status(harness) == 'ai_active'


def test_closes_an_ai_call_whose_caller_hung_up(harness):
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1',
                           'agent': 'SalesAISpecialist'})
    assert resp.status_code == 200
    assert resp.get_json()['closed'] is True
    assert _status(harness) == 'ended'
    assert harness.hangups == ['sid-1']          # the leg is ended too (already gone: harmless)
    event = WebhookEvent.query.filter_by(call_id=harness.call_id, event_type='ai_hangup').one()
    assert event.payload['status_before'] == 'ai_active'


def test_closes_a_call_the_post_prompt_already_parked_for_a_person(harness):
    """First the post-prompt saw a handoff to the queue and set 'waiting',
    then the hook reported the caller gone."""
    call = db.session.get(Call, harness.call_id)
    call.status = 'waiting'
    db.session.commit()
    assert _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1'}).status_code == 200
    assert _status(harness) == 'ended'


def test_another_legs_hook_is_refused(harness):
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-other'})
    assert resp.status_code == 409
    assert _status(harness) == 'ai_active'
    assert harness.hangups == []


def test_a_bad_call_token_is_refused(harness):
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1', 'ctk': 'forged'})
    assert resp.status_code == 403
    assert _status(harness) == 'ai_active'


def test_an_ended_call_is_left_as_it_is(harness):
    call = db.session.get(Call, harness.call_id)
    call.update_status('ended', end_reason='completed')
    db.session.commit()
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1'})
    assert resp.status_code == 200
    assert resp.get_json()['closed'] is False
    assert harness.hangups == []
    assert db.session.get(Call, harness.call_id).end_reason == 'completed'


@pytest.mark.parametrize('body', [{}, {'call_db_id': 'x', 'call_id': 'sid-1'}, {'call_db_id': 1}])
def test_missing_fields_are_rejected(harness, body):
    assert _post(harness, body).status_code == 400


def test_a_hook_with_no_call_token_is_refused(harness):
    resp = _post(harness, {'call_db_id': harness.call_id, 'call_id': 'sid-1', 'ctk': ''})
    assert resp.status_code == 403
    assert harness.hangups == []
