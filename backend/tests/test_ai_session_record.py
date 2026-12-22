"""register-ai-leg records which AI session took the call (ai_session event)
and keeps Call.ai_agent_name current. The receiving side's proof of a
handoff; see flow_custom_queue_ai."""
import base64

import pytest
from flask import Flask

from app import db
from app.utils.url_utils import call_context_token
from app.api.calls import calls_bp
from app.models import Call, CallLeg, WebhookEvent, Workspace
from app.models.user import User


def _auth():
    return {'Authorization': 'Basic ' + base64.b64encode(b'svc:svc-secret').decode()}


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.delenv('INTERNAL_AUTH_USER', raising=False)
    monkeypatch.delenv('INTERNAL_AUTH_PASSWORD', raising=False)
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'svc')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'svc-secret')
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
                      TESTING=True, SECRET_KEY='x', JWT_SECRET_KEY='x')
    db.init_app(app)
    app.register_blueprint(calls_bp, url_prefix='/api/calls')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='WS'); db.session.add(ws); db.session.flush()
        user = User(workspace_id=ws.id, email='a@example.test', password_hash='x', name='A')
        db.session.add(user); db.session.flush()
        call = Call(workspace_id=ws.id, user_id=user.id, signalwire_call_sid='sid-1',
                    from_number='+15550001111', destination='+15550002222', destination_type='phone',
                    direction='inbound', handler_type='ai', status='ai_active', ai_agent_name='Receptionist')
        db.session.add(call); db.session.commit()
        yield app, call.id


def test_each_agent_render_is_recorded_in_order_and_deduped(harness):
    app, call_id = harness
    c = app.test_client()
    # triage renders twice (re-render / retry), then the specialist
    for name, sid in (('CallCenterTriageAgent', 'b1'), ('CallCenterTriageAgent', 'b1'),
                      ('GenericAISpecialist', 'b2')):
        r = c.post(f'/api/calls/{call_id}/register-ai-leg',
                   json={'signalwire_sid': sid, 'agent_name': name,
                         'ctk': call_context_token(str(call_id))}, headers=_auth())
        assert r.status_code == 200
    with app.app_context():
        rows = (WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_session')
                .order_by(WebhookEvent.created_at.asc(), WebhookEvent.id.asc()).all())
        assert [r.payload['agent_name'] for r in rows] == ['CallCenterTriageAgent', 'GenericAISpecialist']
        # Outbound SWML keys AGENT_ROUTE_MAP on this; registration must not touch it.
        assert db.session.get(Call, call_id).ai_agent_name == 'Receptionist'


def test_a_register_without_a_name_records_nothing_and_still_succeeds(harness):
    app, call_id = harness
    r = app.test_client().post(f'/api/calls/{call_id}/register-ai-leg',
                               json={'signalwire_sid': 'b1', 'ctk': call_context_token(str(call_id))},
                               headers=_auth())
    assert r.status_code == 200
    with app.app_context():
        assert WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_session').count() == 0
        assert db.session.get(Call, call_id).ai_agent_name == 'Receptionist'


@pytest.mark.parametrize('token', [None, '', 'forged'])
def test_a_register_without_the_calls_own_token_is_refused(harness, token):
    """The agent routes are public and call ids are sequential: the service
    credential alone must not let a render re-point another call's AI leg."""
    app, call_id = harness
    r = app.test_client().post(f'/api/calls/{call_id}/register-ai-leg',
                               json={'signalwire_sid': 'theirs', 'agent_name': 'X', 'ctk': token},
                               headers=_auth())
    assert r.status_code == 403
    with app.app_context():
        assert WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_session').count() == 0
        assert CallLeg.query.filter_by(signalwire_sid='theirs').count() == 0


def test_a_token_for_another_call_is_refused(harness):
    app, call_id = harness
    r = app.test_client().post(f'/api/calls/{call_id}/sentiment',
                               json={'score': -1, 'reason': 'x',
                                     'ctk': call_context_token(str(call_id + 1))},
                               headers=_auth())
    assert r.status_code == 403
