"""The agents sign their callback URLs with a token unless told otherwise.

With credentials in the URL, every SWML an agent renders carries the webhook
password, and the agent routes are public. So token mode is the default, and
WEBHOOK_URL_AUTH=basic asks for credentials in the URL by name.
"""
import os
import sys
from urllib.parse import parse_qs, urlparse

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)
import backend_link  # noqa: E402

URL = 'https://cc.example.test/api/webhooks/call-status'


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'signalwire')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'semi-public-webhook-cred')
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'server-only-internal-secret')
    monkeypatch.delenv('WEBHOOK_URL_AUTH', raising=False)


def test_a_callback_url_carries_a_token_by_default(creds):
    url = backend_link._signed_webhook_url(URL)

    assert urlparse(url).username is None
    assert 'semi-public-webhook-cred' not in url
    assert parse_qs(urlparse(url).query).get('_wt')


def test_basic_puts_the_credentials_in_the_url_when_asked_for(creds, monkeypatch):
    monkeypatch.setenv('WEBHOOK_URL_AUTH', 'basic')

    url = backend_link._signed_webhook_url(URL)

    assert urlparse(url).username == 'signalwire'
    assert '_wt' not in parse_qs(urlparse(url).query)
