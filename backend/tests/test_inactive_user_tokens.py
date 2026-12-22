"""A deactivated user's tokens stop working everywhere.

require_auth and /refresh check is_active, and so do the @jwt_required
routes (the Call Fabric token mint, contacts, AI control). Verifying only
the signature there would let a deactivated user's access token keep
working until it expired.
"""
from app import db
from app.models.user import User
from app.utils.jwt_utils import token_user_is_gone

from test_end_reason_classification import app  # noqa: F401  (fixture)


def _user(**fields):
    user = User(email='dana@example.test', name='Dana', **fields)
    user.set_password('a-good-password-1')
    db.session.add(user)
    db.session.commit()
    return user


def test_an_active_users_token_stands(app):
    user = _user(is_active=True)
    assert token_user_is_gone({'user_id': str(user.id), 'sub': str(user.id)}) is False


def test_a_deactivated_users_token_is_refused(app):
    user = _user(is_active=False)
    assert token_user_is_gone({'user_id': str(user.id), 'sub': str(user.id)}) is True


def test_a_deleted_users_token_is_refused(app):
    assert token_user_is_gone({'user_id': '999999', 'sub': '999999'}) is True
