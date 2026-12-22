"""What a new install is told when it cannot work yet: a bad encryption key
stops the boot, and a database nobody can sign in to is reported to the
login page."""
import pytest
from cryptography.fernet import Fernet

import app as app_module
from app.utils import demo_config


def test_missing_key_stops_the_boot(monkeypatch):
    monkeypatch.delenv('SUBSCRIBER_PASSWORD_KEY', raising=False)
    with pytest.raises(RuntimeError, match='Missing required environment variable: SUBSCRIBER_PASSWORD_KEY'):
        app_module._require_fernet_key()


@pytest.mark.parametrize('bad', ['your-generated-fernet-key-here', 'abc', '   '])
def test_placeholder_or_random_key_stops_the_boot(monkeypatch, bad):
    monkeypatch.setenv('SUBSCRIBER_PASSWORD_KEY', bad)
    with pytest.raises(RuntimeError, match='SUBSCRIBER_PASSWORD_KEY'):
        app_module._require_fernet_key()


def test_real_key_passes(monkeypatch):
    monkeypatch.setenv('SUBSCRIBER_PASSWORD_KEY', Fernet.generate_key().decode())
    app_module._require_fernet_key()


def _with_admin(monkeypatch, exists, *, tenancy=False, signup='false'):
    monkeypatch.setattr(demo_config, 'tenancy_mode_active', lambda: tenancy)
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', signup)
    monkeypatch.setattr(demo_config, '_an_admin_exists', lambda: exists)
    return demo_config.first_account_needed()


def test_no_admin_and_no_signup_needs_a_first_account(monkeypatch):
    assert _with_admin(monkeypatch, False) is True


def test_an_admin_is_enough(monkeypatch):
    assert _with_admin(monkeypatch, True) is False


def test_open_signup_is_a_way_in(monkeypatch):
    assert _with_admin(monkeypatch, False, signup='true') is False


def test_hosted_mode_never_says_it(monkeypatch):
    assert _with_admin(monkeypatch, False, tenancy=True) is False


def test_a_database_that_cannot_be_read_says_nothing(monkeypatch):
    def broken():
        raise RuntimeError('no database')
    monkeypatch.setattr(demo_config, 'tenancy_mode_active', lambda: False)
    monkeypatch.setenv('ALLOW_PUBLIC_REGISTRATION', 'false')
    monkeypatch.setattr(demo_config, '_an_admin_exists', broken)
    assert demo_config.first_account_needed() is False
