"""The call-context agents read per request carries the language recorded on
this call, not only past calls', so an agent the caller reaches mid-call (an
AI specialist) greets them and carries on in it."""
import base64
from datetime import datetime

import pytest
from flask import Flask

from app import db
from app.models import Call, User, Workspace
from app.utils.url_utils import call_context_token


@pytest.fixture()
def ctx_app(monkeypatch):
    monkeypatch.setenv('INTERNAL_AUTH_USER', 'agents')
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'internal-secret')
    from app.api.internal import internal_bp
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    app.register_blueprint(internal_bp, url_prefix='/api/internal')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Lang WS')
        db.session.add(ws)
        db.session.flush()
        owner = User(workspace_id=ws.id, email='owner@example.test', password_hash='x', role='admin')
        db.session.add(owner)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=owner.id, signalwire_call_sid='lang-call',
                    destination='+15555550100', destination_type='phone', direction='inbound',
                    status='ai_active', caller_language='es-ES', created_at=datetime.utcnow())
        db.session.add(call)
        db.session.commit()
        yield app.test_client(), call
        db.session.remove()
        db.drop_all()


def test_the_call_context_carries_this_calls_language(ctx_app):
    client, call = ctx_app
    auth = base64.b64encode(b'agents:internal-secret').decode()

    resp = client.get(f'/api/internal/call-context?call_db_id={call.id}&ctk={call_context_token(call.id)}',
                      headers={'Authorization': f'Basic {auth}'})

    assert resp.status_code == 200
    assert resp.get_json()['caller_language'] == 'es-ES'
