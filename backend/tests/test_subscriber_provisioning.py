"""A new agent's Fabric subscriber.

SignalWire returns a created subscriber the same way it lists them: a Fabric
resource wrapper with the email (the token reference) nested under
``subscriber``. Reading only the top level, a brand-new agent's softphone
fails with "Subscriber data missing username/email field".
"""
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from flask import Flask

from app import db
from app.models import User, Workspace

# A real create response, as logged (ids shortened).
CREATED = {
    'id': 'resource-2b9a', 'project_id': 'project-69a9', 'display_name': 'Kim Test', 'type': 'subscriber',
    'subscriber': {'id': 'subscriber-aac2', 'email': 'kim.test@example.com', 'first_name': 'Kim',
                   'last_name': 'Test', 'display_name': 'Kim Test'},
}


@pytest.fixture()
def fabric_app(monkeypatch):
    monkeypatch.setenv('SUBSCRIBER_PASSWORD_KEY', Fernet.generate_key().decode())
    import app.utils.secrets_box as secrets_box
    secrets_box._load_key.cache_clear()   # use this test's key...

    calls = SimpleNamespace(addresses_for=None)

    class Subscribers:
        def create(self, **payload):
            return CREATED

        def list_addresses(self, subscriber_id):
            calls.addresses_for = subscriber_id
            return {'data': [{'name': 'kim-test'}]}

    fake = SimpleNamespace(fabric=SimpleNamespace(subscribers=Subscribers()))
    import app.api.fabric as fabric
    monkeypatch.setattr(fabric.sw_client, 'get_client', lambda: fake)

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Fabric WS')
        db.session.add(ws)
        db.session.flush()
        user = User(workspace_id=ws.id, email='kim.test@example.com', password_hash='x', name='Kim Test',
                    role='agent')
        db.session.add(user)
        db.session.commit()
        yield SimpleNamespace(user=user, calls=calls, fabric=fabric)
        db.session.remove()
        db.drop_all()
    secrets_box._load_key.cache_clear()   # ...and only this test's


def test_a_new_agent_gets_a_subscriber_from_the_wrapped_response(fabric_app):
    fabric_app.fabric._create_permanent_subscriber(fabric_app.user)
    user = fabric_app.user
    # The token reference is the nested email; the resource id addresses it.
    assert user.signalwire_username == 'kim.test@example.com'
    assert user.signalwire_subscriber_id == 'resource-2b9a'
    assert fabric_app.calls.addresses_for == 'resource-2b9a'
    assert user.signalwire_address == '/private/kim-test'
    assert user.get_subscriber_password()


def test_flattening_keeps_the_resource_id_and_lifts_the_email(fabric_app):
    flat = fabric_app.fabric._flatten_subscriber(CREATED)
    assert flat['id'] == 'resource-2b9a' and flat['email'] == 'kim.test@example.com'
    assert flat['first_name'] == 'Kim'
