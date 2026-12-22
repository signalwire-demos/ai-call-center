"""The Authorization header every access-token route reads.

``authenticate_request`` is the one place a bearer token becomes a user. It
takes a scheme and exactly one credential; a header with anything after the
token is refused whole, not trimmed to its valid part.
"""
from datetime import timedelta

import pytest
from flask import Flask, jsonify, request

from app import db
from app.models import User, Workspace
from app.utils.decorators import require_auth
from app.utils.jwt_utils import generate_tokens


@pytest.fixture()
def bearer_app():
    from app.api.admin import admin_bp

    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='bearer-test-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        SECRET_KEY='bearer-test-secret',
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(admin_bp, url_prefix='/api/admin')

    @app.route('/whoami')
    @require_auth
    def whoami():
        return jsonify({'id': request.current_user.id})

    with app.app_context():
        db.create_all()
        ws = Workspace(name='Bearer WS')
        db.session.add(ws)
        db.session.flush()
        admin = User(workspace_id=ws.id, email='admin@example.test', password_hash='x',
                     name='Admin', role='admin')
        agent = User(workspace_id=ws.id, email='agent@example.test', password_hash='x',
                     name='Agent', role='agent')
        db.session.add_all([admin, agent])
        db.session.commit()
        yield {
            'client': app.test_client(),
            'admin': admin,
            'admin_token': generate_tokens(admin.id)['access_token'],
            'agent_token': generate_tokens(agent.id)['access_token'],
        }
        db.session.remove()
        db.drop_all()


ADMIN_ROUTE = '/api/admin/users'


@pytest.mark.parametrize('path', ['/whoami', ADMIN_ROUTE])
def test_a_plain_bearer_token_is_accepted(bearer_app, path):
    resp = bearer_app['client'].get(
        path, headers={'Authorization': f"Bearer {bearer_app['admin_token']}"})
    assert resp.status_code == 200


@pytest.mark.parametrize('path', ['/whoami', ADMIN_ROUTE])
@pytest.mark.parametrize('shape', [
    'Bearer {token} extra',
    'Bearer {token} {token}',
    'Bearer',
    '{token}',
])
def test_a_header_that_is_not_one_scheme_and_one_token_is_refused(bearer_app, path, shape):
    header = shape.format(token=bearer_app['admin_token'])
    resp = bearer_app['client'].get(path, headers={'Authorization': header})
    assert resp.status_code == 401
    assert resp.get_json()['error'] == 'Invalid authorization header format'


@pytest.mark.parametrize('path', ['/whoami', ADMIN_ROUTE])
def test_no_header_and_a_bad_token_are_refused(bearer_app, path):
    client = bearer_app['client']
    assert client.get(path).status_code == 401
    assert client.get(path, headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_the_admin_gate_still_turns_away_a_non_admin(bearer_app):
    resp = bearer_app['client'].get(
        ADMIN_ROUTE, headers={'Authorization': f"Bearer {bearer_app['agent_token']}"})
    assert resp.status_code == 403
