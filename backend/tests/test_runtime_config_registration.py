"""``GET /api/config/runtime`` must tell the login page whether self-service
signup exists, and that answer must be the same one the register endpoint
enforces. Otherwise a fresh clone-and-own install shows "Create an account"
with a form behind it that answers 403, a dead end for a new operator.
"""
import pytest

from app.utils import demo_config


def _runtime(monkeypatch, *, tenancy):
    # runtime_config() touches the DB for branding and the feature-flag
    # module for the coach; neither is under test here.
    monkeypatch.setattr(demo_config, 'tenancy_mode_active', lambda: tenancy)
    return demo_config.runtime_config()


def test_registration_is_off_by_default(monkeypatch):
    monkeypatch.delenv('ALLOW_PUBLIC_REGISTRATION', raising=False)
    assert demo_config.public_registration_enabled() is False
    assert _runtime(monkeypatch, tenancy=False)['registration_enabled'] is False


@pytest.mark.parametrize('raw', ['true', 'TRUE', ' True '])
def test_only_the_literal_true_enables_it(monkeypatch, raw):
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', raw)
    assert demo_config.public_registration_enabled() is True
    assert _runtime(monkeypatch, tenancy=False)['registration_enabled'] is True


@pytest.mark.parametrize('raw', ['1', 'yes', 'on', 'false', ''])
def test_anything_else_keeps_it_off(monkeypatch, raw):
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', raw)
    assert demo_config.public_registration_enabled() is False


def test_hosted_demo_never_advertises_signup(monkeypatch):
    # /register is @block_in_demo_mode, so even an operator who set the flag
    # on a hosted install must not see the link.
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', 'true')
    assert _runtime(monkeypatch, tenancy=True)['registration_enabled'] is False


def test_the_register_endpoint_uses_the_same_gate(monkeypatch):
    from app.api import auth
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', 'true')
    assert auth._public_registration_enabled() is True
    monkeypatch.delenv('ALLOW_PUBLIC_REGISTRATION')
    assert auth._public_registration_enabled() is False
