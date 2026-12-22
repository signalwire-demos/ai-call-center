"""SignalWire's signature on the phone-number routes.

/api/swml/initial-call, /ai-specialist/<slug> and /queues/<slug>/direct-inbound
are what a number fetches when someone calls it, so they can't carry our
credentials, and anyone can post a made-up call to them: one with a
customer's number gets back a call token that renders that customer's
history. With SIGNALWIRE_SIGNING_KEY set they take only what SignalWire
signed; without it they stay open, so a fresh install needs no extra setup.
"""
import base64
import hashlib
import hmac

import pytest
from flask import Flask, jsonify

from app.utils.signalwire_signature import require_signalwire_signature, signature_valid

KEY = 'PSK_test_signing_key'
BASE = 'https://cc.example.test'


def _json_signature(url, body, key=KEY):
    return hmac.new(key.encode(), (url + body).encode(), hashlib.sha1).hexdigest()


def _form_signature(url, params, key=KEY):
    joined = ''.join(f'{k}{v}' for k, v in sorted(params.items()))
    return base64.b64encode(hmac.new(key.encode(), (url + joined).encode(), hashlib.sha1).digest()).decode()


def test_a_json_request_is_signed_over_the_url_and_raw_body():
    url, body = f'{BASE}/api/swml/initial-call', '{"call":{"call_id":"abc"}}'

    assert signature_valid(KEY, _json_signature(url, body), url, body)
    assert not signature_valid(KEY, _json_signature(url, body, key='another'), url, body)
    assert not signature_valid(KEY, _json_signature(url, body), url, body + ' ')
    assert not signature_valid(KEY, _json_signature(url, body), f'{BASE}/api/swml/other', body)
    assert not signature_valid(KEY, '', url, body)


def test_a_form_request_is_signed_over_its_sorted_params_with_or_without_the_port():
    params = {'To': '+15550006666', 'CallSid': 'CA1', 'From': '+15550005555'}
    body = 'To=%2B15550006666&CallSid=CA1&From=%2B15550005555'
    url = f'{BASE}/api/swml/initial-call'

    assert signature_valid(KEY, _form_signature(url, params), url, body)
    assert signature_valid(KEY, _form_signature('https://cc.example.test:443/api/swml/initial-call', params),
                           url, body)
    assert not signature_valid(KEY, _form_signature(url, {**params, 'From': '+1999'}), url, body)


def test_a_body_hash_in_the_url_has_to_match_the_body():
    body = '{"a":1}'
    url = f'{BASE}/hook?bodySHA256={hashlib.sha256(body.encode()).hexdigest()}'
    signature = _form_signature(url, {})

    assert signature_valid(KEY, signature, url, body)
    assert not signature_valid(KEY, signature, url, '{"a":2}')



def test_a_signature_over_the_url_alone_does_not_vouch_for_a_body():
    # A signature for an empty request, replayed with a body of the sender's
    # choosing, must not pass on the URL-only form.
    url = f'{BASE}/api/swml/initial-call'
    url_only = _form_signature(url, {})

    assert signature_valid(KEY, url_only, url, '')
    assert not signature_valid(KEY, url_only, url, '{"call":{"from":"+15550005555"}}')

@pytest.fixture
def signed_app(monkeypatch):
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: BASE)
    app = Flask(__name__)

    @app.post('/hook')
    @require_signalwire_signature
    def hook():
        return jsonify({'ok': True})

    return app.test_client()


def test_without_a_signing_key_the_route_stays_open(signed_app, monkeypatch):
    monkeypatch.delenv('SIGNALWIRE_SIGNING_KEY', raising=False)

    assert signed_app.post('/hook', data='{}', content_type='application/json').status_code == 200


def test_with_a_signing_key_only_signalwire_gets_through(signed_app, monkeypatch):
    monkeypatch.setenv('SIGNALWIRE_SIGNING_KEY', KEY)
    body = '{"call":{"from":"+15550005555"}}'
    good = _json_signature(f'{BASE}/hook?ref=1', body)

    assert signed_app.post('/hook?ref=1', data=body, content_type='application/json',
                           headers={'X-SignalWire-Signature': good}).status_code == 200
    assert signed_app.post('/hook?ref=1', data=body, content_type='application/json').status_code == 403
    assert signed_app.post('/hook?ref=2', data=body, content_type='application/json',
                           headers={'X-SignalWire-Signature': good}).status_code == 403


@pytest.mark.parametrize('path', [
    '/api/swml/initial-call',
    '/api/swml/ai-specialist/support',
    '/api/queues/support/direct-inbound',
])
def test_the_phone_number_routes_refuse_an_unsigned_call(path, monkeypatch):
    import app.utils.url_utils as url_utils
    import app.api.swml  # noqa: F401  (puts its routes on swml_bp)
    from app.api import swml_bp
    from app.api.queues import queues_bp
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: BASE)
    monkeypatch.setenv('SIGNALWIRE_SIGNING_KEY', KEY)
    app = Flask(__name__)
    app.register_blueprint(swml_bp, url_prefix='/api/swml')
    app.register_blueprint(queues_bp, url_prefix='/api/queues')

    resp = app.test_client().post(path, json={'call': {'from': '+15550005555'}})

    assert resp.status_code == 403
