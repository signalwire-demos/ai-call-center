"""POST /api/internal/transfer-decision: destination telemetry.

Tool names cannot say where a caller went (transfer_to_human falls through to
the assistant when no option was named) and Call.queue_id cannot either (a
legitimate escalate_to_human sets it). This endpoint records the resolved
target per transfer, in order, so a scenario can assert "the first hop out of
triage was the assistant" as product state rather than bot perception.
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
        yield app, call.id


def _post(app, body, headers=None):
    # As the agent does: forward the token the backend minted for the call.
    from app.utils.url_utils import call_context_token
    if str(body.get('call_db_id') or '').isdigit() and 'ctk' not in body:
        body = {**body, 'ctk': call_context_token(str(body['call_db_id']))}
    return app.test_client().post(
        '/api/internal/transfer-decision', json=body,
        headers=headers if headers is not None else _auth(),
    )


def test_requires_internal_auth(harness):
    app, call_id = harness
    resp = _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'human_queue'},
                 headers={})
    assert resp.status_code == 401


def test_records_the_resolved_target_in_order(harness):
    app, call_id = harness
    r1 = _post(app, {'call_db_id': call_id, 'tool': 'transfer_to_human',
                     'target': 'ai_specialist', 'department': 'sales',
                     'evidence': 'ABSENT', 'fell_through': True,
                     'caller_turn': 'I would prefer'})
    r2 = _post(app, {'call_db_id': call_id, 'tool': 'escalate_to_human',
                     'target': 'human_queue', 'department': 'sales',
                     'source_agent': 'sales_ai_specialist'})
    assert r1.status_code == 201 and r2.status_code == 201
    with app.app_context():
        rows = (WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_transfer')
                .order_by(WebhookEvent.created_at.asc(), WebhookEvent.id.asc()).all())
        assert [r.payload['target'] for r in rows] == ['ai_specialist', 'human_queue']
        assert rows[0].payload['fell_through'] is True
        assert rows[0].payload['ctk_verified'] is True
        assert rows[1].payload['source_agent'] == 'sales_ai_specialist'


def test_seq_is_stored_and_garbage_tolerated(harness):
    app, call_id = harness
    assert _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'human_queue',
                       'seq': 2, 'decided_at': 1758000000.5}).status_code == 201
    assert _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'ai_specialist',
                       'seq': 'first', 'decided_at': 'now'}).status_code == 201
    with app.app_context():
        rows = (WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_transfer')
                .order_by(WebhookEvent.id.asc()).all())
        assert rows[0].payload['seq'] == 2 and rows[0].payload['decided_at'] == 1758000000.5
        assert rows[1].payload['seq'] is None and rows[1].payload['decided_at'] is None


def test_rejects_an_unknown_target_and_a_missing_tool(harness):
    app, call_id = harness
    assert _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'voicemail'}).status_code == 400
    assert _post(app, {'call_db_id': call_id, 'target': 'human_queue'}).status_code == 400
    assert _post(app, {'call_db_id': 999999, 'tool': 't', 'target': 'human_queue'}).status_code == 404


def test_a_bad_call_token_is_refused_but_a_good_one_is_recorded(harness):
    app, call_id = harness
    from app.utils.url_utils import call_context_token
    bad = _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'human_queue',
                      'ctk': 'nope'})
    assert bad.status_code == 403
    none = _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'human_queue',
                       'ctk': None})
    assert none.status_code == 403
    with app.app_context():
        good_token = call_context_token(str(call_id))
    good = _post(app, {'call_db_id': call_id, 'tool': 't', 'target': 'human_queue',
                       'ctk': good_token})
    assert good.status_code == 201
    with app.app_context():
        row = WebhookEvent.query.filter_by(call_id=call_id, event_type='ai_transfer').one()
        assert row.payload['ctk_verified'] is True


def test_a_token_with_a_non_ascii_signature_is_refused_not_an_error(harness):
    app, call_id = harness
    from app.utils.url_utils import verify_call_context_token
    assert verify_call_context_token(str(call_id), 'ffffffffff.éé') is False
