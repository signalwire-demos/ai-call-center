"""SignalWire's signature on the requests it makes to us.

SignalWire signs each request with the project's Signing Key (Dashboard > API)
in ``X-SignalWire-Signature`` (``X-Twilio-Signature`` on the compatibility
surface), over the URL it requested and the body it sent:

- JSON (SWML, RELAY): hex(HMAC-SHA1(key, url + raw_body))
- form (compatibility): base64(HMAC-SHA1(key, url + each param's key and
  value, sorted by key)), with the default port present or not, and a
  ``bodySHA256`` query param standing in for a JSON body.

The same two schemes the agents' SDK checks
(signalwire.core.security.webhook_validator). The phone-number routes use it:
they're what a SignalWire number fetches when someone calls it, so they can't
carry our own credentials, and without a check anyone could post a made-up
call to them.

Off until ``SIGNALWIRE_SIGNING_KEY`` is set, so a fresh install works with no
extra setup; set it for anything public.
"""
import base64
import functools
import hashlib
import hmac
import logging
import os
from urllib.parse import parse_qsl, urlparse, urlunparse

from flask import jsonify, request

logger = logging.getLogger(__name__)

SIGNATURE_HEADERS = ('X-SignalWire-Signature', 'X-Twilio-Signature')


def signing_key():
    return (os.getenv('SIGNALWIRE_SIGNING_KEY') or '').strip() or None


def _digest(key, message):
    return hmac.new(key.encode('utf-8'), message.encode('utf-8'), hashlib.sha1).digest()


def _same(a, b):
    return hmac.compare_digest(str(a), str(b))


def _with_and_without_default_port(url):
    parsed = urlparse(url)
    default = {'http': 80, 'https': 443}.get(parsed.scheme)
    if not parsed.hostname or default is None or parsed.port not in (None, default):
        return [url]
    host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    other = host if parsed.port else f'{host}:{default}'
    return [url, urlunparse(parsed._replace(netloc=other))]


def _body_hash(url):
    return dict(parse_qsl(urlparse(url).query, keep_blank_values=True)).get('bodySHA256')


def signature_valid(key, signature, url, raw_body):
    """Whether ``signature`` is SignalWire's for a request to ``url`` carrying
    ``raw_body`` (the body as sent, before any parsing)."""
    if not signature:
        return False
    if _same(_digest(key, url + raw_body).hex(), signature):
        return True
    params = parse_qsl(raw_body, keep_blank_values=True) if raw_body else []
    for candidate in _with_and_without_default_port(url):
        body_hash = _body_hash(candidate)
        if body_hash is not None and not _same(
                hashlib.sha256(raw_body.encode('utf-8')).hexdigest(), body_hash):
            continue
        shapes = [params]
        # A signature over the URL alone covers no body: it stands for an
        # empty one, or one the signed URL's bodySHA256 vouches for. Taken for
        # any body (as the SDK's validator does), a signature for an empty
        # request would carry whatever body was put with it.
        if not raw_body or body_hash is not None:
            shapes.append([])
        for shape in shapes:
            joined = ''.join(f'{k}{v}' for k, v in sorted(shape, key=lambda kv: kv[0]))
            expected = base64.b64encode(_digest(key, candidate + joined)).decode('ascii')
            if _same(expected, signature):
                return True
    return False


def require_signalwire_signature(f):
    """Refuse a request SignalWire didn't sign, when SIGNALWIRE_SIGNING_KEY is
    set. The URL checked is the one SignalWire was given: our public URL and
    the path and query requested."""
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        key = signing_key()
        if key:
            from app.utils.url_utils import get_base_url
            url = get_base_url().rstrip('/') + request.full_path.rstrip('?')
            signature = next((request.headers.get(h) for h in SIGNATURE_HEADERS
                              if request.headers.get(h)), None)
            if not signature_valid(key, signature, url, request.get_data(cache=True, as_text=True)):
                logger.warning('%s: SignalWire signature %s (rejected)', request.path,
                               'missing' if not signature else 'did not match')
                return jsonify({'error': 'Not signed by SignalWire'}), 403
        return f(*args, **kwargs)
    return wrapper
