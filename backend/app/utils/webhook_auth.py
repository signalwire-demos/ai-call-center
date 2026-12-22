"""
Webhook authentication for SignalWire-originated requests.

SignalWire's standard mechanism for authenticating inbound webhooks (SWML
script callbacks, transcription/summary callbacks, etc.) is HTTP Basic
Auth credentials embedded in the request URL. The platform passes those
credentials through as a standard ``Authorization: Basic ...`` header on
every callback. This module validates that header.

Configuration via env (in ``.env``):

    WEBHOOK_AUTH_USER=<username>
    WEBHOOK_AUTH_PASSWORD=<random-string>
    WEBHOOK_AUTH_REQUIRED=false  # Optional escape hatch. Default (unset)
                                 # enforces; only 'false' downgrades to
                                 # soft-logging.
    INTERNAL_AUTH_USER=<username>      # Segregated secret for the private
    INTERNAL_AUTH_PASSWORD=<random>    # /api/internal/* API, ctk / tap-stream
                                       # HMACs and the callback-URL tokens.
                                       # Required at boot unless
                                       # WEBHOOK_URL_AUTH=basic. With it unset
                                       # the internal API falls back to
                                       # WEBHOOK_AUTH_*. Keep it distinct. See
                                       # _expected_internal_credentials().

    WEBHOOK_URL_AUTH=basic       # Optional. Producers sign callback URLs with
                                 # a path-bound HMAC token by default; 'basic'
                                 # puts the WEBHOOK_AUTH creds in the URL
                                 # instead (rendered SWML is public, so that
                                 # publishes them). The inbound side below
                                 # accepts both either way.

Backend code that hands SignalWire a URL to call back goes through
``app.utils.url_utils.signed_webhook_url``, which applies whichever scheme
``WEBHOOK_URL_AUTH`` selects; the AI agents mirror it in
ai-agents/main_agent.py.

Secure-by-default: :func:`require_webhook_auth` enforces (rejects with 401)
unless ``WEBHOOK_AUTH_REQUIRED=false`` is explicitly set. Soft mode logs a
warning when credentials are missing or wrong but still calls the handler;
it exists only as a temporary migration window for a deployment that hasn't
yet rotated its webhook URLs to carry credentials. The private routes
between the backend and ai-agents use :func:`require_internal_auth`, which
ignores this flag and always enforces (they expose decrypted credentials and
a destructive reset). The app also fails at boot when the credentials are
unset, unless soft mode was explicitly chosen (see ``app/__init__.py``).
"""

from __future__ import annotations

import base64
import hmac
import logging
import os
from functools import wraps
from typing import Callable

from flask import jsonify, request

logger = logging.getLogger(__name__)


def _expected_credentials() -> tuple[str | None, str | None]:
    return os.getenv('WEBHOOK_AUTH_USER'), os.getenv('WEBHOOK_AUTH_PASSWORD')


def _expected_internal_credentials() -> tuple[str | None, str | None]:
    """Credentials for the private backend-to-agent API (:func:`require_internal_auth`).

    Kept separate from the SignalWire-facing WEBHOOK_AUTH creds. By SignalWire's
    own webhook-auth design those creds ride in the ``user:pass@host`` of
    callback URLs that get rendered into SWML the platform fetches from public
    agent routes, so they must be treated as semi-public and can leak. The
    internal routes expose decrypted MCP-gateway credentials and a destructive
    demo reset, and the same secret keys the ctk / tap-stream HMACs, so they get
    their own credential that never appears in any rendered document.

    Falls back to WEBHOOK_AUTH_* when INTERNAL_AUTH_* is unset. Set a distinct
    internal secret on any public host: without it, a WEBHOOK_AUTH leak from a
    rendered SWML also unlocks /api/internal/*.
    """
    user = os.getenv('INTERNAL_AUTH_USER') or os.getenv('WEBHOOK_AUTH_USER')
    pw = os.getenv('INTERNAL_AUTH_PASSWORD') or os.getenv('WEBHOOK_AUTH_PASSWORD')
    return user, pw


def internal_service_auth():
    """requests-compatible ``(user, pass)`` for outbound calls to the other
    internal service surface, the ai-agents admin API. Same trust
    principal as :func:`require_internal_auth`; None when unconfigured so
    ``requests`` sends no header and the fail-closed admin API rejects
    loudly.
    """
    user, pw = _expected_internal_credentials()
    return (user, pw) if (user and pw) else None


def _enforce_mode() -> bool:
    """Whether failed webhook auth rejects (vs soft-logs).

    Secure-by-default: enforcement is on unless ``WEBHOOK_AUTH_REQUIRED`` is
    explicitly set to 'false'. The 'false' escape hatch exists only as a
    short migration window (webhook URLs not yet rotated to carry creds) and
    logs loudly while active.
    """
    return os.getenv('WEBHOOK_AUTH_REQUIRED', 'true').strip().lower() != 'false'


def _parse_basic_auth(header_value: str) -> tuple[str, str] | None:
    """Decode a 'Basic <b64>' header into (user, password). Returns None on
    any parse error rather than raising; the caller treats that as auth failed."""
    if not header_value or not header_value.lower().startswith('basic '):
        return None
    try:
        decoded = base64.b64decode(header_value.split(' ', 1)[1]).decode('utf-8')
    except Exception:
        return None
    if ':' not in decoded:
        return None
    user, _, password = decoded.partition(':')
    return user, password


def _validate_against(
    expected_user: str | None, expected_pw: str | None
) -> tuple[bool, bool]:
    """Constant-time check of the inbound HTTP Basic header against one
    credential pair. Returns ``(configured, authorized)``; ``configured`` is
    False when the expected pair isn't set."""
    if not expected_user or not expected_pw:
        return False, False
    provided = _parse_basic_auth(request.headers.get('Authorization', ''))
    authorized = provided is not None and (
        hmac.compare_digest(provided[0], expected_user)
        and hmac.compare_digest(provided[1], expected_pw)
    )
    return True, authorized


def _validate_url_token() -> tuple[bool, bool]:
    """Validate a path-bound callback token on the request.

    The token scheme replaces ``user:pass@host`` in callback URLs with an
    HMAC bound to the URL's own path, signed with the segregated INTERNAL_AUTH
    secret, so a token lifted out of a rendered SWML grants "POST this one
    endpoint until it expires", not the install's webhook password.

    Returns ``(present, authorized)``. ``present`` is False when the request
    carries no token at all, which is the normal case for a URL signed with
    the Basic scheme; the caller then falls through to the Basic check.
    """
    from app.utils.url_utils import (
        WEBHOOK_TOKEN_EXPIRY_PARAM,
        WEBHOOK_TOKEN_PARAM,
        verify_webhook_url_token,
    )

    token = request.args.get(WEBHOOK_TOKEN_PARAM)
    if not token:
        return False, False
    return True, verify_webhook_url_token(
        request.path,
        token,
        request.args.get(WEBHOOK_TOKEN_EXPIRY_PARAM),
    )


def _validate_request_auth() -> tuple[bool, bool]:
    """Validate an inbound SignalWire callback by either supported scheme.

    Accepts both on purpose: producers are switched by ``WEBHOOK_URL_AUTH`` (see
    :func:`app.utils.url_utils.webhook_url_auth_mode`), and callback URLs that
    SignalWire already stored keep arriving with the scheme they were stored
    with after the setting changes, so switching either way breaks nothing.

    Returns ``(configured, authorized)``:
      - ``configured`` is False only when neither scheme can be checked:
        no WEBHOOK_AUTH pair and no token on the request.
      - ``authorized`` is True when either scheme validates (constant-time).
    """
    token_present, token_ok = _validate_url_token()
    if token_present:
        # A request that brought a token is asserting the token scheme; judge
        # it on that alone. Falling back to Basic on a bad token would let a
        # caller with stale creds bypass a token check that just failed.
        return True, token_ok
    return _validate_against(*_expected_credentials())


def _validate_internal_request_auth() -> tuple[bool, bool]:
    """Validate the inbound HTTP Basic header against the segregated
    INTERNAL_AUTH creds (see :func:`_expected_internal_credentials`)."""
    return _validate_against(*_expected_internal_credentials())


def require_webhook_auth(f: Callable) -> Callable:
    """Validate HTTP Basic Auth on inbound SignalWire webhook requests.

    Secure-by-default (see :func:`_enforce_mode`): rejects with 401 on a
    missing/wrong header unless ``WEBHOOK_AUTH_REQUIRED=false`` downgrades it
    to soft-logging. If credentials aren't configured at all, enforce mode
    returns 500 (fail loud), though the app also fails at boot in that case
    unless soft mode was explicitly chosen.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        enforce = _enforce_mode()
        configured, authorized = _validate_request_auth()

        if not configured:
            if enforce:
                logger.error(
                    "%s: webhook auth enforced but WEBHOOK_AUTH_USER/PASSWORD "
                    "are not configured: refusing request",
                    request.path,
                )
                return jsonify({'error': 'Webhook auth not configured'}), 500
            # Soft mode: nothing to compare against.
            return f(*args, **kwargs)

        if not authorized:
            if enforce:
                logger.warning("%s: webhook auth failed (rejected)", request.path)
                return (
                    jsonify({'error': 'Unauthorized webhook'}),
                    401,
                    {'WWW-Authenticate': 'Basic realm="webhook"'},
                )
            logger.warning(
                "%s: webhook auth failed (allowed: soft mode; unset "
                "WEBHOOK_AUTH_REQUIRED or remove the 'false' override to enforce)",
                request.path,
            )

        return f(*args, **kwargs)

    return wrapper


def require_internal_auth(f: Callable) -> Callable:
    """Strict HTTP Basic auth for the private API between the backend and ai-agents.

    Unlike :func:`require_webhook_auth`, this never runs in soft mode. The
    internal routes expose decrypted MCP-gateway credentials and a
    destructive demo reset, so they reject unauthenticated callers
    regardless of ``WEBHOOK_AUTH_REQUIRED``. Returns 500 if credentials are
    unconfigured (fail loud rather than silently open).
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        configured, authorized = _validate_internal_request_auth()
        if not configured:
            logger.error(
                "%s: internal auth required but INTERNAL_AUTH_USER/PASSWORD "
                "(or the WEBHOOK_AUTH_* fallback) are not configured: "
                "refusing request",
                request.path,
            )
            return jsonify({'error': 'Internal auth not configured'}), 500
        if not authorized:
            logger.warning("%s: internal auth failed (rejected)", request.path)
            return (
                jsonify({'error': 'Unauthorized'}),
                401,
                {'WWW-Authenticate': 'Basic realm="internal"'},
            )
        return f(*args, **kwargs)

    return wrapper


def require_call_token(f: Callable) -> Callable:
    """The request must carry the call's own token for ``<call_db_id>``.

    For routes the AI agents write to on behalf of a call. The agent routes
    are public and call ids are sequential, so the service credential alone
    lets anyone who can reach an agent route have it write to a call of their
    choosing. The token (``ctk`` in the JSON body) is minted by the backend
    when it hands a call to an agent, and the agent can only forward it.
    Use beneath :func:`require_internal_auth`.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        from app.utils.url_utils import verify_call_context_token
        call_db_id = str(kwargs.get('call_db_id') or '').strip()
        body = request.get_json(silent=True) or {}
        if not call_db_id.isdigit() or not verify_call_context_token(
                call_db_id, body.get('ctk')):
            logger.warning("%s: missing or invalid call token (rejected)", request.path)
            return jsonify({'error': 'invalid call token'}), 403
        return f(*args, **kwargs)

    return wrapper


def callback_names_call(call_id=None) -> bool:
    """Whether this callback's URL carries a call's own token, and (given
    ``call_id``) whether it is that call's.

    A callback URL's signature covers its path alone, so by itself it lets
    whoever holds one act on any call they can name. The AI agents put the
    call id and its backend-minted token (``call_db_id``, ``ctk``) on the
    callback URLs they hand out; a handler that changes a call checks them
    here.
    """
    from app.utils.url_utils import verify_call_context_token
    raw = str(request.args.get('call_db_id') or '').strip()
    if not raw.isdigit() or not verify_call_context_token(raw, request.args.get('ctk')):
        return False
    return call_id is None or int(raw) == int(call_id)
