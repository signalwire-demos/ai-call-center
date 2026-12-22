"""An inbound call on a self-hosted install is filed under an admin.

Owning a call lets a user act on it, so the owner is chosen on purpose, the
same one every time, and never whichever user (an agent, possibly) the
database happens to return first.
"""
from app import db
from app.models import User, Workspace
from app.models.user import inbound_call_owner

from test_end_reason_classification import app  # noqa: F401  (fixture)


def _user(ws, email, role, active=True):
    user = User(email=email, workspace_id=ws.id, role=role, is_active=active)
    user.set_password('irrelevant-password')
    db.session.add(user)
    db.session.flush()
    return user


def test_the_oldest_active_admin_owns_inbound_calls(app):
    ws = Workspace(name='owner-test')
    db.session.add(ws)
    db.session.flush()
    _user(ws, 'agent@test.local', 'agent')
    _user(ws, 'gone-admin@test.local', 'admin', active=False)
    admin = _user(ws, 'admin@test.local', 'admin')
    _user(ws, 'later-admin@test.local', 'admin')
    assert inbound_call_owner().id == admin.id


def test_with_no_admin_it_is_the_oldest_user_and_with_nobody_a_system_account(app):
    assert inbound_call_owner().email == 'system@signalwire.local'
    db.session.rollback()
    ws = Workspace(name='owner-test-2')
    db.session.add(ws)
    db.session.flush()
    first = _user(ws, 'first@test.local', 'agent')
    _user(ws, 'second@test.local', 'agent')
    assert inbound_call_owner().id == first.id
