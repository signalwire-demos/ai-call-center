"""The call-context token unlocks a call's caller memory (name, past calls,
last topic) at /api/internal/call-context. It rides in the agent URLs
SignalWire keeps and in access logs, so it expires: a copied token stops
working CALL_CONTEXT_TOKEN_TTL after it was minted.
"""
import hashlib
import hmac

import pytest

from app.utils.url_utils import (
    CALL_CONTEXT_TOKEN_TTL,
    call_context_token,
    verify_call_context_token,
)

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'internal-secret')


def test_a_fresh_token_verifies_for_its_own_call_only():
    token = call_context_token(42, now=NOW)

    assert verify_call_context_token(42, token, now=NOW + 60)
    assert verify_call_context_token('42', token, now=NOW + 60)
    assert not verify_call_context_token(43, token, now=NOW + 60)


def test_a_token_stops_working_after_its_lifetime():
    token = call_context_token(42, now=NOW)

    assert verify_call_context_token(42, token, now=NOW + CALL_CONTEXT_TOKEN_TTL - 1)
    assert not verify_call_context_token(42, token, now=NOW + CALL_CONTEXT_TOKEN_TTL + 1)


def test_the_expiry_cannot_be_pushed_out():
    exp, sig = call_context_token(42, now=NOW).split('.')
    later = f'{int(exp, 16) + 86400:x}.{sig}'

    assert not verify_call_context_token(42, later, now=NOW)


def test_a_token_from_before_the_expiry_is_refused():
    # The older shape: the bare signature over the id, with no expiry.
    legacy = hmac.new(b'internal-secret', b'call-context:42', hashlib.sha256).hexdigest()[:32]

    assert not verify_call_context_token(42, legacy, now=NOW)


@pytest.mark.parametrize('junk', ['', None, '.', 'zz.abc', '1a.', 'not-a-token'])
def test_malformed_tokens_fail_closed(junk):
    assert not verify_call_context_token(42, junk, now=NOW)
