"""URL utilities for handling external URLs and proxies."""
import hashlib
import hmac
import logging
import os
import time
from urllib.parse import quote, urlparse, urlunparse

from flask import request

logger = logging.getLogger(__name__)

# The public origin SignalWire reaches this stack at (ngrok in dev, the real
# domain in prod). One value, three names: PUBLIC_URL is the current one;
# EXTERNAL_URL and AGENT_BASE_URL are honoured as fallbacks so existing .env
# files keep working. The live value can also be set at runtime
# (PUT /api/admin/deployment/public-url) and is then stored in SystemConfig's
# global row, which wins over the environment (see get_base_url()).
PUBLIC_URL_ENV_VARS = ('PUBLIC_URL', 'EXTERNAL_URL', 'AGENT_BASE_URL')
PUBLIC_URL_CONFIG_KEY = 'deployment.public_url'
# The env value that was in force when the runtime value was set. If the env
# has changed since, the operator edited .env after the PUT and that newer
# signal wins; the stored value is then reported as stale, not applied.
PUBLIC_URL_ENV_SEEN_KEY = 'deployment.public_url_env_seen'
# Comma-separated previous hosts whose re-host has not completed yet. Set
# before a re-host is attempted, cleared only when it succeeds, so a failed or
# interrupted PUT is finished by the next one instead of being forgotten.
PUBLIC_URL_PENDING_REHOST_KEY = 'deployment.public_url_pending_rehost'
# The URL the last sync (boot or PUT) pointed SignalWire at. A boot on a
# different host owes that host a re-host: a rotation done by editing .env
# never passes through the PUT.
PUBLIC_URL_LAST_SYNCED_KEY = 'deployment.public_url_last_synced'
_PUBLIC_URL_CACHE_TTL_SECONDS = 5.0
_public_url_cache = {'value': None, 'at': 0.0}


def env_public_url() -> str | None:
    """First configured env value, without a trailing slash. Values that
    point at the in-compose agents host are not public and are skipped."""
    for name in PUBLIC_URL_ENV_VARS:
        val = (os.getenv(name) or '').strip().rstrip('/')
        if val and not val.startswith('http://ai-agents'):
            return val
    return None


def _read_stored_public_url() -> tuple[str | None, str | None]:
    """(stored runtime value, env value seen when it was stored) from
    SystemConfig's GLOBAL row; (None, None) on any failure (no app context,
    DB not migrated yet at first boot, table missing)."""
    try:
        from app.models.system_config import SystemConfig
        val = SystemConfig.get(PUBLIC_URL_CONFIG_KEY, None,
                               workspace_id=SystemConfig.GLOBAL_WORKSPACE_ID)
        seen = SystemConfig.get(PUBLIC_URL_ENV_SEEN_KEY, None,
                                workspace_id=SystemConfig.GLOBAL_WORKSPACE_ID)
    except Exception:
        return None, None
    val = (val or '').strip().rstrip('/')
    if not val:
        return None, None
    if not val.startswith(('https://', 'http://')) or '@' in val.split('//', 1)[1].split('/', 1)[0]:
        logger.error("[deployment] ignoring malformed %s in SystemConfig", PUBLIC_URL_CONFIG_KEY)
        return None, None
    # ``seen`` is None when that row is missing (a runtime value stored
    # without it) and '' when the PUT recorded "no env". Only a recorded
    # value can prove the environment changed.
    return val, (None if seen is None else seen.strip().rstrip('/'))


def _env_changed_since(seen: str | None) -> bool:
    if seen is None:
        return False   # nothing recorded, so nothing to compare
    return (env_public_url() or '') != seen


def stored_public_url_is_stale() -> bool:
    """True when a runtime value exists but the environment changed after it
    was set (the operator edited .env and recreated); env wins then."""
    stored, seen = _read_stored_public_url()
    return bool(stored) and _env_changed_since(seen)


_stale_warned: set[tuple] = set()


def _read_configured_public_url() -> str | None:
    """The runtime-set value that currently applies, or None."""
    stored, seen = _read_stored_public_url()
    if not stored:
        return None
    env_now = env_public_url() or None
    if _env_changed_since(seen):
        # Once per distinct situation per process: this runs on every cache
        # refresh and the condition persists until the next PUT.
        key = (stored, seen, env_now)
        if key not in _stale_warned:
            _stale_warned.add(key)
            logger.warning(
                "[deployment] PUBLIC_URL in the environment changed after the runtime value "
                "was set; the environment (%s) now applies and the stored value (%s) is stale",
                env_now, stored)
        return None
    return stored


def configured_public_url() -> str | None:
    """Cached for a few seconds: get_base_url() runs on every SWML render."""
    now = time.monotonic()
    if now - _public_url_cache['at'] < _PUBLIC_URL_CACHE_TTL_SECONDS:
        return _public_url_cache['value']
    value = _read_configured_public_url()
    _public_url_cache['value'] = value
    _public_url_cache['at'] = now
    return value


def invalidate_public_url_cache() -> None:
    _public_url_cache['at'] = 0.0

# A monitor tap can legitimately remain active for a long call, but the URL
# should not be a permanent bearer credential. This matches the two-hour
# Redis lifetime used for tap control IDs in call_control.py.
TAP_STREAM_URL_TTL_SECONDS = 2 * 60 * 60


def _internal_signing_secret() -> str | None:
    """Secret for backend-minted HMAC tokens (ctk, tap-stream).

    Keyed on the segregated INTERNAL_AUTH secret so a leak of the
    SignalWire-facing WEBHOOK_AUTH creds, which travel semi-publicly in the
    ``user:pass@host`` of SWML callback URLs, can't forge these tokens. Falls
    back to WEBHOOK_AUTH_PASSWORD, then JWT_SECRET_KEY, when
    INTERNAL_AUTH_PASSWORD is unset. Mirrors
    ``webhook_auth._expected_internal_credentials``.
    """
    return (os.getenv('INTERNAL_AUTH_PASSWORD')
            or os.getenv('WEBHOOK_AUTH_PASSWORD')
            or os.getenv('JWT_SECRET_KEY'))


# Longer than any call: the AI legs present the token for as long as the
# call runs (tool calls, transfers, the hangup hook). The token rides in URLs
# SignalWire keeps and in access logs, so it must not outlive the call by much.
CALL_CONTEXT_TOKEN_TTL = 12 * 3600


def _call_context_sig(call_db_id, exp) -> str:
    key = (_internal_signing_secret() or '').encode()
    msg = f'call-context:{call_db_id}:{exp}'.encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def call_context_token(call_db_id, *, now=None) -> str:
    """Unforgeable per-call token binding a ``call_db_id`` to backend intent.

    The AI agent routes are public and resolve
    their tenant config from ``?call_db_id=`` via /api/internal/call-context.
    call_db_id is a sequential DB id, so without a signature an
    unauthenticated attacker could hit ``/receptionist?call_db_id=N`` and
    have the agent render another workspace's queue/branding config
    (confused deputy). The backend mints this token when it hands an agent
    URL to SignalWire; call-context rejects any call_db_id whose token
    doesn't verify. The agent only forwards the token it received and
    never mints one, so a caller who can't produce a valid token for a
    call_db_id gets the inert template config instead of a tenant's.

    HMAC over the segregated INTERNAL_AUTH secret (see
    :func:`_internal_signing_secret`), not the semi-public WEBHOOK_AUTH creds
    that ride in rendered SWML. Truncated to 32 hex chars, which is ample
    against online guessing given call-context also sits behind internal
    Basic auth.

    ``<expiry, hex epoch>.<signature>``: the expiry is signed with the id, so
    a token copied out of a log or SignalWire's call records stops working
    :data:`CALL_CONTEXT_TOKEN_TTL` after the call was handed to the agent.
    """
    exp = int(now if now is not None else time.time()) + CALL_CONTEXT_TOKEN_TTL
    return f'{exp:x}.{_call_context_sig(call_db_id, exp)}'


def verify_call_context_token(call_db_id, token, *, now=None) -> bool:
    """Constant-time check of a :func:`call_context_token`. False on any
    missing/blank/malformed/expired/mismatched token (fail closed)."""
    if not token:
        return False
    exp_hex, _, sig = str(token).partition('.')
    try:
        exp = int(exp_hex, 16)
    except ValueError:
        return False
    # compare_digest raises on a non-ASCII string, and the token is public
    # input on some routes.
    if not sig or not sig.isascii() or exp < (now if now is not None else time.time()):
        return False
    return hmac.compare_digest(_call_context_sig(call_db_id, exp), sig)


def agent_leave_token(call_db_id, agent_id, client_id) -> str | None:
    """Lets the page that joined a call say, as it unloads, that its
    agent's leg is gone (/api/conferences/<name>/agent-left) without the
    access token, which can expire during a long call and can't be refreshed
    from a page that is going away. Bound to the call, the agent and the page
    (its client id). None when there is nothing to sign with."""
    secret = _internal_signing_secret()
    if not secret or not client_id:
        return None
    msg = f'agent-left:{call_db_id}:{agent_id}:{client_id}'.encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def verify_agent_leave_token(call_db_id, agent_id, client_id, token) -> bool:
    """Constant-time check of an :func:`agent_leave_token` (fail closed)."""
    expected = agent_leave_token(call_db_id, agent_id, client_id)
    if not expected or not token:
        return False
    return hmac.compare_digest(expected, str(token))


def _tap_stream_signing_key() -> bytes:
    """Return the server-only key used for tap-ingest URLs.

    Keyed on the segregated INTERNAL_AUTH secret (see
    :func:`_internal_signing_secret`), falling back to WEBHOOK_AUTH_PASSWORD
    then JWT_SECRET_KEY; never an empty or public key. The tap URL grants live
    call-audio access, so its signing key must not be the semi-public
    WEBHOOK_AUTH cred embedded in rendered SWML.
    """
    secret = _internal_signing_secret()
    if not secret:
        raise RuntimeError(
            'Tap stream signing requires INTERNAL_AUTH_PASSWORD, '
            'WEBHOOK_AUTH_PASSWORD or JWT_SECRET_KEY'
        )
    return secret.encode()


def tap_stream_signature(call_id: str, expires_at: int) -> str:
    """Sign one SignalWire tap-ingest URL for a specific call and expiry."""
    message = f'tap-stream:{call_id}:{int(expires_at)}'.encode()
    return hmac.new(
        _tap_stream_signing_key(), message, hashlib.sha256,
    ).hexdigest()


def verify_tap_stream_signature(
    call_id: str,
    expires_at,
    signature,
    *,
    now: int | None = None,
) -> bool:
    """Validate a call-bound tap URL in constant time and fail closed."""
    if not signature:
        return False
    try:
        expiry = int(expires_at)
    except (TypeError, ValueError):
        return False

    current = int(time.time()) if now is None else int(now)
    if expiry < current:
        return False
    # Reject unexpectedly long-lived URLs even if a future call site signs
    # one by mistake. Sixty seconds allows harmless clock/rounding skew.
    if expiry > current + TAP_STREAM_URL_TTL_SECONDS + 60:
        return False
    try:
        expected = tap_stream_signature(str(call_id), expiry)
    except RuntimeError:
        return False
    return hmac.compare_digest(expected, str(signature))


def signed_tap_stream_url(
    base_ws_url: str,
    call_id: str,
    *,
    now: int | None = None,
) -> str:
    """Build the short-lived WebSocket URL handed to SignalWire calling.tap."""
    issued_at = int(time.time()) if now is None else int(now)
    expires_at = issued_at + TAP_STREAM_URL_TTL_SECONDS
    call_path = quote(str(call_id), safe='')
    signature = tap_stream_signature(str(call_id), expires_at)
    return (
        f"{base_ws_url.rstrip('/')}/ws/tap-stream/{call_path}"
        f"?expires={expires_at}&signature={signature}"
    )


def get_base_url(*, fresh: bool = False):
    """Get the base URL for callbacks (the host SignalWire calls back into).

    ``fresh=True`` bypasses the short process cache: anything that writes
    webhook URLs (boot sync, admin sync, rehost, set_public_url) must see the
    persisted value, not what this worker cached up to 5 s ago, or it can
    re-point resources at a URL another worker already replaced.

    The URL never comes from the request. ``X-Forwarded-Host`` and
    ``request.host_url`` are attacker-controllable on an inbound request:
    an attacker who can reach a webhook endpoint (auth-gated, so this is
    defense in depth) could poison the callback URLs we hand SignalWire,
    forking subsequent calls into their domain (where they receive payload
    data, can drop the call, etc.). The configured value is the only
    trustworthy source: operator-controlled, not request-derived.

    Operators set ``PUBLIC_URL`` in .env (``EXTERNAL_URL`` /
    ``AGENT_BASE_URL`` are accepted as legacy names) to the public origin
    SignalWire calls back into (e.g. the ngrok URL during local dev, the
    real domain in production). A value set at runtime through
    PUT /api/admin/deployment/public-url takes precedence. Failing to set
    either raises at the call site rather than silently degrading.
    """
    if fresh:
        invalidate_public_url_cache()
    configured = configured_public_url()
    if configured:
        return configured
    env_url = env_public_url()
    if env_url:
        return env_url

    raise RuntimeError(
        "PUBLIC_URL is not set. Set it in .env to the public origin "
        "SignalWire calls back into (ngrok URL in dev, real domain in "
        "prod). It is never taken from request headers, which a caller "
        "of a webhook could forge."
    )


# ---------------------------------------------------------------------------
# Webhook callback URL authentication
# ---------------------------------------------------------------------------
# SignalWire's native inbound-webhook auth is HTTP Basic parsed out of the
# ``user:pass@host`` we hand back to the platform. That makes WEBHOOK_AUTH a
# permanent, global bearer credential printed into every rendered SWML, and
# the agent routes that render it are public, so it leaks. INTERNAL_AUTH is a
# separate secret so that leak can't unlock /api/internal/*, and the token
# scheme keeps a credential out of the URL altogether.
#
# A callback URL instead carries an HMAC token bound to its own path, signed
# with the segregated internal secret (never rendered anywhere). Leaking one
# grants at most "POST this one endpoint", not "hold the install's webhook
# password".
#
# WEBHOOK_URL_AUTH picks the scheme for outbound URLs, and both schemes are
# accepted inbound, so switching needs no coordinated cutover: see
# WEBHOOK_URL_AUTH below and ``webhook_auth.require_webhook_auth``.
WEBHOOK_TOKEN_PARAM = '_wt'
WEBHOOK_TOKEN_EXPIRY_PARAM = '_wexp'

# Default lifetime for a per-call callback token. Has to outlive the whole
# call: /api/webhooks/call-status fires at hangup and transcription fires
# throughout, and call_watchdog tolerates an 'active' call for 4h. 12h leaves
# room without making the token long-lived enough to be worth harvesting.
WEBHOOK_URL_TOKEN_TTL_SECONDS = 12 * 60 * 60


def webhook_url_auth_mode() -> str:
    """``'token'`` (default) or ``'basic'``.

    Token by default: under 'basic' the webhook password rides in every
    callback URL, and the agent routes that render those URLs are public, so
    the password is published to anyone who fetches one. 'basic' has to be
    asked for by name. The inbound side accepts both regardless, so switching
    back is a setting and a restart.
    """
    return 'basic' if os.getenv(
        'WEBHOOK_URL_AUTH', '').strip().lower() == 'basic' else 'token'


def _webhook_token_path(url: str) -> str:
    """The path a token is bound to. Path only: host and query are excluded so
    an ngrok rotation or an extra query param doesn't invalidate a live token."""
    return urlparse(url).path or '/'


def _webhook_token_signing_secret() -> str | None:
    """The only key allowed to sign/verify a callback token.

    Deliberately not :func:`_internal_signing_secret`, which falls back to
    ``WEBHOOK_AUTH_PASSWORD``. Signing with that would be self-defeating: it's
    the credential the token exists to stop exposing, so a leaked SWML would let
    anyone forge a token for any path, and the scheme would look hardened while
    providing nothing. No fallback, no ``JWT_SECRET_KEY`` either: token mode
    requires a real segregated secret or it doesn't engage at all.

    Both minting and verification go through here, so the two can never
    disagree about which key is authoritative; a mint-strict / verify-loose
    split would accept forged tokens.
    """
    return os.getenv('INTERNAL_AUTH_PASSWORD') or None


def webhook_url_token(url: str, expires_at: int | None) -> str:
    """HMAC binding one callback URL's path (and optional expiry) to us.

    Signed with :func:`_webhook_token_signing_secret` (the segregated
    INTERNAL_AUTH secret), not WEBHOOK_AUTH. Signing with the credential we're
    trying to stop exposing would defeat the point.

    ``expires_at=None`` mints a non-expiring token. That is required for URLs
    stored persistently on the SignalWire side (a phone number's
    ``call_relay_script_url``, the managed swml_webhook resources): those are
    written once and fetched for months, so a TTL there would silently break
    inbound calls when it lapsed. Such a token is still path-scoped and
    unlocks nothing else.
    """
    key = (_webhook_token_signing_secret() or '').encode()
    expiry_part = '' if expires_at is None else str(int(expires_at))
    msg = f'webhook-url:{_webhook_token_path(url)}:{expiry_part}'.encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def verify_webhook_url_token(
    path: str,
    token,
    expires_at=None,
    *,
    now: int | None = None,
) -> bool:
    """Constant-time check of a callback token. Fails closed on anything odd.

    ``expires_at`` absent/blank means the caller presented a non-expiring
    token; it still has to match the non-expiring signature for this path, so
    an attacker can't downgrade an expiring token by dropping the parameter.
    """
    if not token:
        return False
    if not _webhook_token_signing_secret():
        return False

    expiry: int | None = None
    if expires_at not in (None, ''):
        try:
            expiry = int(expires_at)
        except (TypeError, ValueError):
            return False
        current = int(time.time()) if now is None else int(now)
        if expiry < current:
            return False

    # Sign against the path alone (see _webhook_token_path).
    expected = webhook_url_token(f'http://placeholder{path}', expiry)
    return hmac.compare_digest(expected, str(token))


def _basic_auth_webhook_url(url: str) -> str:
    """Basic scheme: WEBHOOK_AUTH creds in the ``user:pass@host``."""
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


def _token_webhook_url(url: str, *, ttl_seconds: int | None) -> str:
    """Token scheme: a path-bound HMAC in the query string, no credentials."""
    if not _webhook_token_signing_secret():
        # No segregated secret to sign with. Degrade to the Basic scheme
        # rather than either (a) handing SignalWire a URL our own inbound
        # check would reject, or (b) signing with WEBHOOK_AUTH_PASSWORD,
        # which would look hardened while being forgeable from any leaked
        # SWML. Loud, because the operator asked for token mode and isn't
        # getting it.
        logger.warning(
            'WEBHOOK_URL_AUTH=token ignored: INTERNAL_AUTH_PASSWORD is not '
            'set, so there is no secret that is safe to sign callback '
            'tokens with. Falling back to credentials-in-URL.'
        )
        return _basic_auth_webhook_url(url)
    expires_at = None if ttl_seconds is None else int(time.time()) + ttl_seconds
    token = webhook_url_token(url, expires_at)
    parsed = urlparse(url)
    extra = f'{WEBHOOK_TOKEN_PARAM}={token}'
    if expires_at is not None:
        extra = f'{WEBHOOK_TOKEN_EXPIRY_PARAM}={expires_at}&{extra}'
    query = f'{parsed.query}&{extra}' if parsed.query else extra
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path,
                       parsed.params, query, parsed.fragment))


def signed_webhook_url(url: str, *, persistent: bool = False) -> str:
    """Authenticate a URL that SignalWire will later POST back to.

    Every backend producer goes through here, so the scheme is switchable in
    one place (:func:`webhook_url_auth_mode`); the AI agents mirror it in
    ai-agents/main_agent.py.

    ``persistent=True`` for a URL SignalWire stores rather than uses once (a
    phone number's script URL, a managed swml_webhook resource): those get a
    non-expiring token, because a lapsed one would break inbound calls silently.
    Per-call callbacks leave it False and get a 12h token.

    With neither WEBHOOK_AUTH nor an internal secret configured the URL is
    returned unchanged, to pair with the soft-mode behaviour of
    :func:`app.utils.webhook_auth.require_webhook_auth`.
    """
    if webhook_url_auth_mode() == 'token':
        return _token_webhook_url(
            url,
            ttl_seconds=None if persistent else WEBHOOK_URL_TOKEN_TTL_SECONDS,
        )
    return _basic_auth_webhook_url(url)
