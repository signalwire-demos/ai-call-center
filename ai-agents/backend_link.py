"""How the agents service reaches the backend: the credentials it sends, the
signed callback URLs it hands the platform, and the per-call lookups (the
call's workspace context, the active queues).
"""
import hashlib
import hmac
import logging
import os
import re
import threading
import time
from urllib.parse import quote, urlparse, urlunparse


# uvicorn's access log prints each request's full path, and the agent URLs
# SignalWire fetches carry the call-context token (?ctk=), which unlocks that
# call's caller memory. Keep it out of the log.
_CTK_IN_PATH = re.compile(r'([?&]ctk=)[^&\s]+')


class _MaskCallToken(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                _CTK_IN_PATH.sub(r'\1***', a) if isinstance(a, str) else a
                for a in record.args
            )
        return True


logging.getLogger('uvicorn.access').addFilter(_MaskCallToken())


# These agent routes are public (nginx's auth_basic is commented out and the
# SDK's own check is disabled), so whatever a rendered SWML contains is
# readable by anyone who GETs /receptionist. Putting WEBHOOK_AUTH in the
# callback URLs publishes the install's webhook password.
#
# Token mode puts an HMAC bound to the callback's own path in the URL instead,
# signed with INTERNAL_AUTH_PASSWORD, which never appears in any rendered
# document. It must stay byte-compatible with the backend's
# app/utils/url_utils.py: the backend verifies what we mint here, so the
# message format, truncation and parameter names are a shared contract.
WEBHOOK_TOKEN_PARAM = '_wt'
WEBHOOK_TOKEN_EXPIRY_PARAM = '_wexp'
WEBHOOK_URL_TOKEN_TTL_SECONDS = 12 * 60 * 60


def _webhook_token_signing_secret():
    """INTERNAL_AUTH_PASSWORD only, with no fallback, matching the backend.

    Falling back to WEBHOOK_AUTH_PASSWORD would sign the token with the
    credential token mode keeps out of the URL, so a leaked SWML would let
    anyone forge tokens. No secret means no token mode.
    """
    return os.getenv('INTERNAL_AUTH_PASSWORD') or None


def _basic_auth_webhook_url(url: str) -> str:
    """The basic scheme: WEBHOOK_AUTH credentials in the ``user:pass@host``."""
    user = os.getenv('WEBHOOK_AUTH_USER')
    pw = os.getenv('WEBHOOK_AUTH_PASSWORD')
    if not user or not pw:
        return url
    parsed = urlparse(url)
    host = parsed.hostname or ''
    if parsed.port:
        host = f"{host}:{parsed.port}"
    netloc = f"{quote(user, safe='')}:{quote(pw, safe='')}@{host}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params,
                       parsed.query, parsed.fragment))


def _for_call(url: str, call_db_id, ctk) -> str:
    """``url`` naming the call it is about, with the token the backend
    minted for that call. The signature on a callback URL covers its path
    alone; handlers that change a call also check these."""
    if not call_db_id or not ctk:
        return url
    sep = '&' if '?' in url else '?'
    return f"{url}{sep}call_db_id={quote(str(call_db_id))}&ctk={quote(str(ctk))}"


def _signed_webhook_url(url: str) -> str:
    """Authenticate a URL the platform will call back into the backend.

    The path-bound HMAC by default; ``WEBHOOK_URL_AUTH=basic`` puts the
    webhook credentials in the URL instead. The backend accepts both schemes,
    so switching is a setting and a restart either way.

    If the env for the selected scheme isn't set, basic returns the URL
    unchanged and token falls back to basic. The backend's soft mode logs
    rather than rejects.
    """
    if os.getenv('WEBHOOK_URL_AUTH', '').strip().lower() == 'basic':
        return _basic_auth_webhook_url(url)

    secret = _webhook_token_signing_secret()
    if not secret:
        print(
            '[agent] WEBHOOK_URL_AUTH=token ignored: INTERNAL_AUTH_PASSWORD is '
            'not set, so there is no secret safe to sign callback tokens with. '
            'Falling back to credentials-in-URL.',
            flush=True,
        )
        return _basic_auth_webhook_url(url)

    parsed = urlparse(url)
    expires_at = int(time.time()) + WEBHOOK_URL_TOKEN_TTL_SECONDS
    # Path only, and the same message string the backend signs (see
    # url_utils._webhook_token_path / webhook_url_token).
    message = f'webhook-url:{parsed.path or "/"}:{expires_at}'.encode()
    token = hmac.new(
        secret.encode(), message, hashlib.sha256,
    ).hexdigest()[:32]
    extra = f'{WEBHOOK_TOKEN_EXPIRY_PARAM}={expires_at}&{WEBHOOK_TOKEN_PARAM}={token}'
    query = f'{parsed.query}&{extra}' if parsed.query else extra
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path,
                       parsed.params, query, parsed.fragment))

def _internal_auth():
    """HTTP Basic tuple for the backend's private ``@require_internal_auth``
    routes (call-context, agent-assignments, mcp-gateways, register-ai-leg,
    sentiment). Returns None when creds aren't set so ``requests`` sends no
    Authorization header (backend fail-loud handles the misconfig).

    Reads the segregated INTERNAL_AUTH_* secret first, falling back to
    WEBHOOK_AUTH_*. This must mirror the backend's
    ``webhook_auth._expected_internal_credentials`` exactly, since backend and
    agents share one docker-compose env: if the operator rotates to a distinct
    INTERNAL_AUTH secret, both sides pick it up together and internal calls
    keep authenticating."""
    user = os.getenv('INTERNAL_AUTH_USER') or os.getenv('WEBHOOK_AUTH_USER')
    pw = os.getenv('INTERNAL_AUTH_PASSWORD') or os.getenv('WEBHOOK_AUTH_PASSWORD')
    return (user, pw) if (user and pw) else None


# Configuration
BACKEND_URL = os.getenv('BACKEND_URL', 'http://backend:5000')


def get_active_queues():
    """Fetch active queue configs from the backend at startup.

    This runs once, at process boot, and seeds the template contexts, so
    one failed fetch would leave them on the hardcoded sales/support
    fallback until the container restarts. On a docker-compose cold start
    the backend often takes 10-15s to be ready (postgres healthchecks,
    migrations), so this retries with exponential backoff for about 30s.

    An empty queue list is an answer, not a failure: an admin may have
    disabled every queue, and falling back to sales and support would be
    wrong then.

    Calls the backend names (``call_db_id``) rebuild their contexts from
    the workspace's queues on every request (``configure_triage_queues``),
    so queue changes reach those calls without a restart. Only requests
    with no call context run on this boot list.
    """
    import requests
    import time
    fallback = [
        {'slug': 'sales', 'display_name': 'Sales', 'description': 'Sales inquiries and purchases', 'ai_agent_route': '/sales-ai'},
        {'slug': 'support', 'display_name': 'Support', 'description': 'Technical support and issue resolution', 'ai_agent_route': '/support-ai'},
    ]
    # Six attempts with 1s, 2s, 4s, 8s, 16s waits between them: about 31s,
    # which covers a normal docker-compose cold start with margin while
    # still surfacing a real outage.
    delays = [0, 1, 2, 4, 8, 16]
    last_error = None
    for attempt, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            resp = requests.get(f"{BACKEND_URL}/api/queues/config/active", timeout=5)
            if resp.ok:
                queues = resp.json().get('queues', [])
                # An empty list is a valid response: an admin may have
                # disabled every queue. Don't paper over that with the
                # hardcoded fallback.
                print(
                    f"Loaded {len(queues)} active queues from backend "
                    f"(attempt {attempt + 1}/{len(delays)}): "
                    f"{[q['slug'] for q in queues]}",
                    flush=True,
                )
                return queues
            last_error = f"HTTP {resp.status_code}"
        except Exception as e:
            last_error = str(e)
        print(
            f"queues/config/active fetch attempt {attempt + 1}/{len(delays)} "
            f"failed: {last_error}; retrying in {delays[attempt + 1] if attempt + 1 < len(delays) else 'no more'}s",
            flush=True,
        )

    print(
        f"WARNING: All {len(delays)} attempts to fetch queues failed "
        f"(last error: {last_error}). Falling back to hardcoded "
        f"sales/support. Operator should investigate the backend.",
        flush=True,
    )
    return fallback


# ---------------------------------------------------------------------------
# Per-call tenant config
#
# The backend appends ?call_db_id={id} to every agent URL it hands the
# platform. GET /api/internal/call-context resolves that call's workspace
# server-side (agent routes are public, so nothing tenant-shaped is ever
# trusted from the URL itself) and returns the workspace's queues, KB
# assignments, MCP gateways and agent config in one payload. The dynamic-
# config callback shapes the ephemeral agent from it; requests without a
# call_db_id (health checks, direct pokes) run on the boot/template config,
# which carries no tenant data.
# ---------------------------------------------------------------------------
# Returned when a call does name a workspace but we could not reach the
# backend to find out which. Distinct from None ("no tenant context asked
# for"), because the two must not be handled the same way: None means run on
# the template config, and doing that for a real tenant call binds the default
# workspace's KB collection and MCP gateways, serving one workspace's data
# and its gateway credentials to another during a transient backend blip.
_CTX_UNAVAILABLE = object()
# The backend refused the token presented for the call id.
_CTX_REJECTED = object()

_CTX_TTL_SECONDS = 30.0
_ctx_cache = {}  # call_db_id(str) -> (payload_or_None, fetched_at)
_ctx_cache_lock = threading.Lock()


def fetch_call_context(call_db_id, ctk=None):
    """Tenant config for one call, cached per call_db_id for the TTL.

    Synchronous with a short timeout: worst case one internal HTTP call
    per call per 30s window; every SWAIG request for the same call reuses
    the cache. Failures negative-cache so a down backend costs one timeout
    per window, not per request. Returns None (template config) only when
    no call was named.

    ``ctk`` is the backend-minted call-context token. A call id whose token
    the backend refuses returns ``_CTX_REJECTED``: the request named a call
    it cannot prove it is handling, so it gets no workspace's knowledge
    base or external tools, the template's included.
    """
    import time
    import requests
    if not call_db_id:
        return None
    # Cache key includes the token: an unsigned or forged request must not be
    # served a payload cached by a legitimate signed request for the same
    # (currently active, enumerable) call_db_id, which would bypass the
    # backend's confused-deputy check within the TTL window.
    key = f"{call_db_id}:{ctk or ''}"
    with _ctx_cache_lock:
        hit = _ctx_cache.get(key)
        if hit and time.time() - hit[1] < _CTX_TTL_SECONDS:
            return hit[0]
    payload = None
    try:
        resp = requests.get(
            f"{BACKEND_URL}/api/internal/call-context",
            params={'call_db_id': str(call_db_id), 'ctk': ctk or ''},
            auth=_internal_auth(),
            timeout=3,
        )
        if resp.ok:
            payload = resp.json()
        elif resp.status_code == 403:
            # Forged or unsigned call_db_id. Not cached, so a legitimate
            # signed retry for the same id still resolves. Log the call id
            # only, since the cache key embeds the signed ctk.
            print(f"Warning: call-context for call {call_db_id} rejected (403)", flush=True)
            return _CTX_REJECTED
        else:
            print(f"Warning: call-context for call {call_db_id} returned HTTP {resp.status_code}", flush=True)
            payload = _CTX_UNAVAILABLE
    except Exception as e:
        print(f"Warning: call-context fetch failed for call {call_db_id}: {e}", flush=True)
        payload = _CTX_UNAVAILABLE
    with _ctx_cache_lock:
        if len(_ctx_cache) > 512:
            _ctx_cache.clear()
        _ctx_cache[key] = (payload, time.time())
    return payload
