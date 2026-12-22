"""
Hosted-mode gates: the single source of truth for whether this instance
runs as a hosted multi-workspace demo.

The public build ships no hosted features. A private extension package
(``callcenter_demo``) may install itself through :mod:`app.hosted`; only
then, and only with ``TENANCY_MODE=true`` set, do these helpers report
hosted mode and the gated code paths do anything. Without the extension
every helper short-circuits to "normal single-workspace deployment".

Do not add hosted-specific logic anywhere that doesn't go through one of
these helpers or a hook in :mod:`app.hosted`.
"""

from __future__ import annotations

import os


def tenancy_mode_active() -> bool:
    """True when this instance runs as a hosted, multi-workspace demo.

    Requires both the ``TENANCY_MODE`` (or legacy ``DEMO_MODE``) env flag
    and the hosted extension package (``callcenter_demo``) to be installed;
    see :mod:`app.hosted`. The public build has no hosted features, so the
    flag alone does nothing: a clone-and-own install that sets it by
    mistake stays a normal single-workspace deployment rather than a
    half-configured one. Read at every call.
    """
    from app.hosted import hooks
    if not hooks.active:
        return False
    return (
        os.getenv('TENANCY_MODE', '').strip().lower() == 'true'
        or os.getenv('DEMO_MODE', '').strip().lower() == 'true'
    )


def public_registration_enabled() -> bool:
    """Gate for self-service ``POST /api/auth/register``.

    Off by default: accounts are created by an admin via /api/admin/users
    (Settings > User Management) or seeded from ADMIN_EMAIL/ADMIN_PASSWORD
    at boot. Operators who want open signup (behind their own captcha and
    rate-limit layer) opt in with ``ALLOW_PUBLIC_REGISTRATION=true``. Read
    per call so the env flag applies without a restart of the process that
    imported it. Consumed by the register endpoint and by runtime_config(),
    so the login page and the API always agree.
    """
    return os.getenv('ALLOW_PUBLIC_REGISTRATION', 'false').strip().lower() == 'true'


def is_demo_mode() -> bool:
    """True if the running instance is the public hosted demo.

    Alias of :func:`tenancy_mode_active`: every hosted-demo gate (verify
    flow, outbound caps, inbound limiter, recording default, registration
    block, runtime config) keys off workspace mode. Kept as the name many
    call sites use; new code should call tenancy_mode_active().
    """
    return tenancy_mode_active()


# Isolation is the tenancy auto-filter plus explicit workspace predicates at
# the socket auth points. Hosted visitors are workspace-scoped users with
# their own role ('visitor', see models/user.py), not workspace admins; that
# split is what bounds which /api/admin/* actions they can perform, since the
# data filter alone says nothing about side effects.


def first_account_needed() -> bool:
    """True on a self-hosted install where nobody can sign in: signup is off
    and no active admin exists. The login page then says how to create the
    first account instead of showing a form nobody can get through."""
    if is_demo_mode() or public_registration_enabled():
        return False
    try:
        return not _an_admin_exists()
    except Exception:
        return False


def _an_admin_exists() -> bool:
    from app.models.user import User, ROLE_ADMIN
    return User.query.filter_by(role=ROLE_ADMIN, is_active=True).first() is not None


def runtime_config() -> dict:
    """Public-safe runtime config for the frontend.

    Exposed via ``GET /api/config/runtime`` (no auth) so the UI can
    decide whether to render the login form or the demo landing card,
    which phone numbers to show, etc. Never include secrets here:
    this endpoint is intentionally unauthenticated.
    """
    branding = None
    try:
        from app.models.system_config import SystemConfig
        branding = SystemConfig.get_branding_config()
    except Exception:
        branding = None

    # Hosted-only fields come from the extension (demo numbers, workspace
    # TTL, repo CTA); the public build serves the inert defaults.
    from app.hosted import hooks
    extras = hooks.runtime_extras() if is_demo_mode() else {}

    from app.utils.feature_flags import coach_available
    return {
        'demo_mode': is_demo_mode(),
        # Self-service signup is off unless ALLOW_PUBLIC_REGISTRATION=true.
        # Exposed so the login page can stop advertising a
        # "Create an account" link that would only 403; a clone-and-own
        # install signs in with the seeded admin and creates users from
        # Settings > User Management instead.
        'registration_enabled': public_registration_enabled() and not is_demo_mode(),
        'first_account_needed': first_account_needed(),
        'demo_phone_numbers': extras.get('demo_phone_numbers') or [],
        # A hosted deployment's "send a test caller" tool is switched on.
        'test_calls_available': bool(extras.get('test_calls_available')),
        # AI Coach visibility. Off by default (COACH_ENABLED), and in the
        # demo only where the hosted build allows it (per-minute billing);
        # folds both in so the frontend reads one boolean: true shows the
        # live panel, false shows "coming soon".
        'coach_enabled': coach_available(),
        # Workspace lifetime for landing/banner copy; the operator can
        # tune WORKSPACE_TTL_DAYS, so the UI must not hardcode "7 days".
        'workspace_ttl_days': extras.get('workspace_ttl_days'),
        # "Clone this yourself" target for the demo CTA. Demo-only: a
        # clone-and-own deployment has no reason to advertise a repo.
        'repo_url': extras.get('repo_url'),
        # White-label branding, public by design: the login page
        # must render the brand before any auth exists. Name/logo/colors
        # only, never secrets.
        'branding': branding,
    }


# Standard 403 body emitted when an action is refused in demo mode
# (outbound dial, destructive deletes, etc.). Frontend keys off
# ``code: demo_blocked`` to render a generic "not available in demo"
# toast; verb-specific phrasing isn't needed because the user
# already knows what action they tried to take.
DEMO_BLOCKED_RESPONSE = {
    'error': 'That action is not available in demo mode.',
    'code': 'demo_blocked',
}


def block_in_demo_mode(f):
    """Decorator that refuses the request with 403 when :func:`is_demo_mode`.

    Use on any endpoint that should soft-fail in the public demo:
    outbound dial (so visitors can't ring real phone numbers),
    destructive deletes against seed fixtures (so visitors can't
    nuke the demo for everyone else), etc.

    The form/UI still renders: per the demo's transparency goal we
    show what the feature does, then refuse only the actual
    server-side mutation. The frontend axios interceptor catches the
    403 and toasts.

    Clone-and-own deployments pass through unchanged when
    ``is_demo_mode()`` is false.

    This only catches server-mediated actions. A browser-direct Call
    Fabric SDK dial bypasses the backend entirely; frontend UI gating
    (CallFabricContext.makeCall) handles that path.
    """
    from functools import wraps

    @wraps(f)
    def wrapped(*args, **kwargs):
        if is_demo_mode():
            from flask import jsonify
            return jsonify(DEMO_BLOCKED_RESPONSE), 403
        return f(*args, **kwargs)
    return wrapped
