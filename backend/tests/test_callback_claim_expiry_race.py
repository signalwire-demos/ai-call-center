"""The atomic claim re-checks expiry in the WHERE.

Both claim sites (``PUT /<id>/claim`` and the auto-claim inside
``POST /<id>/dial``) guard with a Python ``cb.is_expired`` check and then
run an atomic ``UPDATE ... RETURNING`` to settle races between two agents
clicking Claim at once. Filtering that UPDATE on ``completed_at IS NULL``
alone would leave expiry a check-then-act: a callback that lapses between
the Python read and the UPDATE would be claimed anyway. With expiry in the
WHERE, the row's own predicate decides, not a stale read.

These tests force that interleaving by making the Python guard pass
(``is_expired`` patched False) over a row that is expired in the database,
which is what the race produces.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.api.callbacks import callbacks_bp
from app.models import User, Workspace
from app.models.callback import Callback
from app.utils.jwt_utils import generate_tokens


@pytest.fixture()
def claim_app():
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='life03-test-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        SECRET_KEY='life03-test-secret',
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(callbacks_bp, url_prefix='/api/callbacks')
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _seed(expires_in):
    """Commit a workspace, an agent, and a pending callback; return (cb, token)."""
    workspace = Workspace(name='LIFE-03')
    db.session.add(workspace)
    db.session.flush()
    agent = User(
        workspace_id=workspace.id,
        email='claimer@example.test',
        password_hash='not-used',
        name='Claimer',
    )
    db.session.add(agent)
    db.session.flush()
    cb = Callback(
        workspace_id=workspace.id,
        phone_number='+15550001111',
        expires_at=datetime.utcnow() + expires_in,
    )
    db.session.add(cb)
    db.session.commit()
    tokens = generate_tokens(agent.id)
    return cb, tokens['access_token'], agent


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def test_claim_refuses_a_row_that_expired_after_the_python_guard(claim_app, monkeypatch):
    """The race: guard says fresh, the row says expired. The UPDATE decides."""
    cb, token, _ = _seed(timedelta(hours=-1))          # already lapsed in the DB
    monkeypatch.setattr(Callback, 'is_expired', property(lambda self: False))

    client = claim_app.test_client()
    resp = client.put(f'/api/callbacks/{cb.id}/claim', headers=_auth(token))

    assert resp.status_code == 409, resp.get_json()
    # Not 'Already claimed by another agent': nobody claimed it, it lapsed.
    assert resp.get_json()['error'] == 'Callback has expired'
    assert db.session.get(Callback, cb.id).claimed_by_agent_id is None


def test_claim_still_succeeds_for_a_live_callback(claim_app):
    """Control: the new predicate must not break the ordinary claim."""
    cb, token, agent = _seed(timedelta(hours=6))

    client = claim_app.test_client()
    resp = client.put(f'/api/callbacks/{cb.id}/claim', headers=_auth(token))

    assert resp.status_code == 200, resp.get_json()
    assert db.session.get(Callback, cb.id).claimed_by_agent_id == agent.id


def test_dial_auto_claim_refuses_a_row_that_expired_after_the_python_guard(
    claim_app, monkeypatch
):
    """The dial endpoint auto-claims through a second copy of the same SQL.

    It gets its own test because the two statements are literal duplicates:
    fixing one and assuming the other came along is how they would drift.
    The 409 lands before any outbound dial is attempted, so no SignalWire
    client is involved."""
    cb, token, _ = _seed(timedelta(hours=-1))
    monkeypatch.setattr(Callback, 'is_expired', property(lambda self: False))
    monkeypatch.setattr('app.api.callbacks.is_demo_mode', lambda: False)

    client = claim_app.test_client()
    resp = client.post(f'/api/callbacks/{cb.id}/dial', headers=_auth(token))

    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()['error'] == 'Callback has expired'
    assert db.session.get(Callback, cb.id).claimed_by_agent_id is None
