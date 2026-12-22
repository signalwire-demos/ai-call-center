"""The DemoShop connection's stored login follows the gateway's.

The gateway checks DEMO_MCP_USER / DEMO_MCP_PASSWORD. The External Tools
connection holds its own copy, seeded once by a migration as demo/demo, so
with the .env.example user (mcpservice) every DemoShop tool call would get a
401 unless the stored login is brought in line with the gateway's.
"""
import pytest
from cryptography.fernet import Fernet
from flask import Flask

from app import db
from app.models import McpGatewayConfig, Workspace
from app.services import bundled_gateway
from app.utils import secrets_box
from app.utils.secrets_box import decrypt_secret, encrypt_secret

KEY = Fernet.generate_key().decode()


@pytest.fixture()
def app(monkeypatch):
    monkeypatch.setenv('SUBSCRIBER_PASSWORD_KEY', KEY)
    secrets_box._load_key.cache_clear()
    application = Flask(__name__)
    application.config.update(SQLALCHEMY_DATABASE_URI='sqlite://',
                              SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(application)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()
    secrets_box._load_key.cache_clear()


def _gateway(url='http://demo-mcp-gateway:8100', user='demo', password='demo', auth_type='basic'):
    ws = Workspace(name='w')
    db.session.add(ws)
    db.session.flush()
    row = McpGatewayConfig(workspace_id=ws.id, name='DemoShop (bundled)', gateway_url=url,
                           auth_type=auth_type, auth_user=user,
                           auth_password_encrypted=encrypt_secret(password), bound_agent_ids=[])
    db.session.add(row)
    db.session.commit()
    return row


def _login(row):
    row = db.session.get(McpGatewayConfig, row.id)
    return row.auth_user, decrypt_secret(row.auth_password_encrypted)


def test_a_seeded_demo_login_takes_the_gateways(app, monkeypatch):
    monkeypatch.setenv('DEMO_MCP_USER', 'mcpservice')
    monkeypatch.setenv('DEMO_MCP_PASSWORD', 'the-real-one')
    template, visitor = _gateway(), _gateway(url='http://demo-mcp-gateway:8100/')

    assert bundled_gateway.sync_bundled_gateway_login() == 2

    assert _login(template) == ('mcpservice', 'the-real-one')
    assert _login(visitor) == ('mcpservice', 'the-real-one')


def test_another_gateway_and_a_matching_login_are_left_alone(app, monkeypatch):
    monkeypatch.setenv('DEMO_MCP_USER', 'mcpservice')
    monkeypatch.setenv('DEMO_MCP_PASSWORD', 'the-real-one')
    theirs = _gateway(url='https://mcp.example.com', user='them', password='theirs')
    right = _gateway(user='mcpservice', password='the-real-one')
    stored = db.session.get(McpGatewayConfig, right.id).auth_password_encrypted

    assert bundled_gateway.sync_bundled_gateway_login() == 0

    assert _login(theirs) == ('them', 'theirs')
    assert db.session.get(McpGatewayConfig, right.id).auth_password_encrypted == stored


def test_without_the_password_the_backend_cannot_know_and_changes_nothing(app, monkeypatch):
    monkeypatch.setenv('DEMO_MCP_USER', 'mcpservice')
    monkeypatch.delenv('DEMO_MCP_PASSWORD', raising=False)
    row = _gateway()

    assert bundled_gateway.sync_bundled_gateway_login() == 0
    assert _login(row) == ('demo', 'demo')


def test_the_user_defaults_to_the_gateways_own_default(app, monkeypatch):
    monkeypatch.delenv('DEMO_MCP_USER', raising=False)
    monkeypatch.setenv('DEMO_MCP_PASSWORD', 'changed')
    row = _gateway()

    assert bundled_gateway.sync_bundled_gateway_login() == 1
    assert _login(row) == ('demo', 'changed')


def test_a_connection_set_to_another_auth_type_is_the_operators_choice(app, monkeypatch):
    monkeypatch.setenv('DEMO_MCP_PASSWORD', 'the-real-one')
    row = _gateway(auth_type='bearer')

    assert bundled_gateway.sync_bundled_gateway_login() == 0
    assert _login(row) == ('demo', 'demo')
