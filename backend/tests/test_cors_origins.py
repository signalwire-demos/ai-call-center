"""Which browser origins may call the API and open the Socket.IO connection.

Socket.IO refuses an origin that isn't listed, its own included. The
production compose file passes PUBLIC_URL but not CORS_ORIGINS, so the
deployment's public origin is always on the list; otherwise a dashboard
served from the real domain would never get its live connection.
"""
import pytest

from app import _cors_origins

LOCALHOST = ['http://localhost', 'http://localhost:3000', 'http://localhost:3100',
             'http://localhost:5173']


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ('CORS_ORIGINS', 'PUBLIC_URL', 'EXTERNAL_URL', 'AGENT_BASE_URL'):
        monkeypatch.delenv(name, raising=False)


def test_the_deployments_own_public_origin_is_allowed(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://calls.example.com/')

    assert _cors_origins() == LOCALHOST + ['https://calls.example.com']


def test_a_listed_origin_list_keeps_its_order_and_gains_the_public_one(monkeypatch):
    monkeypatch.setenv('CORS_ORIGINS', 'https://app.example.com, https://calls.example.com')
    monkeypatch.setenv('EXTERNAL_URL', 'https://calls.example.com:443/base')

    assert _cors_origins() == ['https://app.example.com', 'https://calls.example.com']


def test_a_non_default_port_is_part_of_the_origin(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'http://Calls.Example.com:8443')

    assert _cors_origins()[-1] == 'http://calls.example.com:8443'


def test_a_malformed_public_url_adds_nothing(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://calls.example.com:notaport')

    assert _cors_origins() == LOCALHOST


def test_an_empty_value_is_the_default_not_an_empty_list(monkeypatch):
    monkeypatch.setenv('CORS_ORIGINS', '')

    assert _cors_origins() == LOCALHOST


def test_the_in_compose_agents_address_is_not_a_public_origin(monkeypatch):
    monkeypatch.setenv('AGENT_BASE_URL', 'http://ai-agents:8080')

    assert _cors_origins() == LOCALHOST


def test_a_wildcard_is_still_refused(monkeypatch):
    monkeypatch.setenv('CORS_ORIGINS', '*')

    with pytest.raises(RuntimeError):
        _cors_origins()
