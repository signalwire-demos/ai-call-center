"""Passwords over bcrypt's 72-byte limit are refused with a reason.

bcrypt reads only the first 72 bytes. Older releases silently cut the rest
(any password sharing those 72 bytes then signs in too); bcrypt 5 raises,
which would surface as a bare 500. So the limit is ours to enforce.
"""
import pytest

from app.models.user import User

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


def test_a_password_over_72_bytes_is_refused_not_truncated():
    with pytest.raises(ValueError):
        User(email='x@example.test').set_password('a' * 73)
    with pytest.raises(ValueError):
        User(email='x@example.test').set_password('é' * 37)        # 74 bytes, 37 characters
    User(email='x@example.test').set_password('a' * 72)


def test_adding_a_user_with_a_too_long_password_says_why(xfer_app):
    from flask import current_app
    from app.api.admin import admin_bp
    current_app._get_current_object().register_blueprint(admin_bp, url_prefix='/api/admin')
    resp = xfer_app.client.post('/api/admin/users', json={
        'email': 'long@example.test', 'name': 'Long', 'role': 'agent', 'password': 'p' * 80,
    }, headers=xfer_app.as_user(xfer_app.sam))
    assert resp.status_code == 400 and '72' in resp.get_json()['error']
    assert User.query.filter_by(email='long@example.test').count() == 0
