"""Have the AI call me: the outbound call joins the contact's history.

The endpoint links the workspace's contact for the dialed number when the
client names none, so the demo's "call me" call appears on the visitor's own
contact. It links only that workspace's contact, because the memory writers
key off call.contact_id.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import Flask, g
from flask_jwt_extended import JWTManager

from app import db
from app.models import Call, Contact, User, Workspace
from app.utils.jwt_utils import generate_tokens

SECRET = 'unit-test-jwt-secret-key-0123456789-abcdefghijkl'


@pytest.fixture()
def outbound_app(monkeypatch):
    import app.services.signalwire_api as sw
    dialed = []

    def create_call(phone, swml_url, status_callback=None):
        dialed.append(phone)
        return SimpleNamespace(sid=f'sid-out-{len(dialed)}')

    monkeypatch.setattr(sw, 'get_signalwire_api', lambda: SimpleNamespace(create_call=create_call))
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: 'https://host.example')
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url)
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_update', lambda call: None)
    monkeypatch.delenv('DEMO_MODE', raising=False)

    from app.api.ai_control import ai_control_bp
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY=SECRET,
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        JWT_VERIFY_SUB=False,
        TESTING=True,
    )
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(ai_control_bp, url_prefix='/api/ai')
    with app.app_context():
        db.create_all()
        mine = Workspace(name='Mine')
        theirs = Workspace(name='Theirs')
        db.session.add_all([mine, theirs])
        db.session.flush()
        user = User(workspace_id=mine.id, email='agent@example.test', password_hash='x',
                    name='Agent', role='admin')
        own_contact = Contact(workspace_id=mine.id, phone='+15555550123', display_name='Me')
        other_contact = Contact(workspace_id=theirs.id, phone='+15555550199', display_name='Them')
        db.session.add_all([user, own_contact, other_contact])
        db.session.commit()

        @app.before_request
        def _scope():
            # create_app resolves this from the token.
            g.workspace_id = mine.id

        token = generate_tokens(user.id)['access_token']

        def dial(**body):
            resp = app.test_client().post(
                '/api/ai/outbound-call', json={'agent_type': 'outbound-sales', **body},
                headers={'Authorization': f'Bearer {token}'},
            )
            assert resp.status_code == 200, resp.get_json()
            return db.session.get(Call, resp.get_json()['call_id'])

        yield SimpleNamespace(dial=dial, own=own_contact, other=other_contact)
        db.session.remove()
        db.drop_all()


def test_the_call_joins_the_dialed_contacts_history(outbound_app):
    call = outbound_app.dial(phone='+1 (555) 555-0123')
    assert call.contact_id == outbound_app.own.id
    assert db.session.get(Contact, outbound_app.own.id).total_calls == 1


def test_another_workspaces_contact_is_never_linked(outbound_app):
    call = outbound_app.dial(phone='+15555550199')
    assert call.contact_id is None


def test_a_named_contact_is_kept(outbound_app):
    call = outbound_app.dial(phone='+15555550123', contact_id=outbound_app.own.id)
    assert call.contact_id == outbound_app.own.id
