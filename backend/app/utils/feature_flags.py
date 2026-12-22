"""Feature flags for capabilities that ship in the codebase but stay off
until they're production-ready.

Off by default everywhere (hosted demo and clone-and-own) so neither a public
visitor nor a developer who pulls the repo lands on an unfinished path. An
operator opts in explicitly via the env var. Flags are read per-request so a
flip needs no redeploy.
"""

from __future__ import annotations

import os
from functools import wraps

from flask import jsonify


def coach_enabled() -> bool:
    """AI Coach (sidecar). Off unless ``COACH_ENABLED=true``.

    The sidecar targets a pre-release SignalWire ``calling.ai_sidecar`` verb
    whose suggestion stream isn't verified end-to-end yet, and it bills per
    minute, so it stays behind this flag until it's production-ready. The
    frontend renders a "coming soon" affordance while it's off.
    """
    return os.getenv('COACH_ENABLED', '').strip().lower() == 'true'


def coach_available() -> bool:
    """Whether the coach can be used on this deployment by the people on
    it: switched on, and, where visitors are members of the public (demo
    mode), only if the hosted build has taken that on with its own limits."""
    if not coach_enabled():
        return False
    from app.utils.demo_config import is_demo_mode
    if not is_demo_mode():
        return True
    from app.hosted import hooks
    return bool(hooks.coach_in_demo())


COACH_DISABLED_RESPONSE = {
    'error': 'The AI assistant (Assist) is not enabled on this deployment yet.',
    'code': 'coach_disabled',
}


def require_coach_enabled(f):
    """Refuse the request with 403 unless :func:`coach_available`: the coach
    is reachable only on a deployment that has set ``COACH_ENABLED=true``,
    and in demo mode only where the hosted build allows it.
    """

    @wraps(f)
    def wrapped(*args, **kwargs):
        if not coach_available():
            return jsonify(COACH_DISABLED_RESPONSE), 403
        return f(*args, **kwargs)

    return wrapped
