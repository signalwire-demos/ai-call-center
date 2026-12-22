"""Admin actions (Fabric sync and rehost, the gateway Test button, a KB
reindex) show the operator why an item failed. That text can quote the signed
callback URL we sent SignalWire, or the URL a request called, so credentials
in it are masked; the rest of the reason is kept.
"""
import pytest
import requests

from app.utils.errors import operator_reason


def test_credentials_in_a_quoted_url_are_masked():
    reason = operator_reason(RuntimeError(
        '422: primary_request_url https://svc:hunter2@cc.example.test/api/swml/initial-call is invalid'))

    assert 'hunter2' not in reason
    assert 'cc.example.test/api/swml/initial-call is invalid' in reason


def test_a_callback_token_is_masked():
    reason = operator_reason(RuntimeError(
        'rejected https://cc.example.test/api/webhooks/x?_wexp=1&_wt=tok0123456789'))

    assert 'tok0123456789' not in reason


def test_a_long_reason_is_cut():
    assert len(operator_reason(RuntimeError('x' * 5000))) <= 303


def test_an_exception_with_no_message_is_named():
    assert operator_reason(TimeoutError()) == 'TimeoutError'


def test_an_empty_reply_body_stays_empty():
    assert operator_reason('') == ''


def test_the_gateway_test_masks_the_url_it_could_not_reach(monkeypatch):
    from app.api.mcp_gateways import _GatewayProbeError, _safe_get

    def unreachable(url, **kwargs):
        raise requests.exceptions.ConnectionError(f'Max retries exceeded with url: {url}')

    monkeypatch.setattr('app.api.mcp_gateways.requests.get', unreachable)
    with pytest.raises(_GatewayProbeError) as exc:
        _safe_get('https://admin:s3cret@93.184.216.34/services', headers={}, auth=None, timeout=1)

    assert 'Gateway unreachable' in str(exc.value)
    assert 's3cret' not in str(exc.value)
