"""Hosted-mode extension seam.

The public build is a single-workspace call center. A private extension
package (``callcenter_demo``) turns the same code into a hosted,
multi-visitor demo: workspaces per visitor, phone-number pairing, seat
pools, reapers. None of that ships here. Instead, every place the public
code would need a hosted-mode decision calls a hook on :data:`hooks`;
the defaults below are the clone-and-own behaviour, and the extension
replaces them at boot via :func:`register`.

Rule: public code never imports the extension. It imports ``hooks`` and
asks. If the extension is absent, ``hooks.active`` is False and
``app.utils.demo_config.tenancy_mode_active()`` is False regardless of env.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


class HostedHooks:
    """Default (public, single-workspace) implementations. Every method is
    safe to call in any mode; the extension overrides them."""

    #: True only when an extension registered itself.
    active = False

    # --- inbound telephony ------------------------------------------------
    def inbound_ratelimit_reject(self, caller_number: Optional[str]) -> Optional[dict]:
        """SWML to answer with when the caller is over a per-number cap, else None."""
        return None

    def workspace_for_number(self, number: Optional[str]):
        """(workspace_id, owner_user_id) the number is verified for, else None."""
        return None

    def note_rejected_inbound(self, number: Optional[str], source: str) -> None:
        return None

    def unverified_reject_swml(self) -> dict:
        return {"version": "1.0.0", "sections": {"main": [{"hangup": {}}]}}

    def handle_sms_inbound(self, request) -> bool:
        """Consume an inbound SMS (pairing codes). False = not handled."""
        return False

    # --- outbound telephony -----------------------------------------------
    def outbound_denial(self, workspace_id, phone_number):
        """(json_body, status) refusing an outbound dial, else None."""
        return None

    def verified_number(self, workspace_id) -> Optional[str]:
        return None

    # --- identity / sessions ---------------------------------------------
    def acquire_seat(self, user):
        """A leased subscriber seat for a workspace-bound user, else None
        (meaning: use the user's own permanent subscriber)."""
        return None

    def resolve_workspace_id(self, public_id: str):
        return None

    def peek_workspace_id(self, request):
        """Workspace bound to the request's session cookie, else None."""
        return None

    def claims_are_stale(self, payload: dict) -> bool:
        """A token carrying hosted-session claims is stale unless the
        extension says otherwise."""
        return True

    def verify_status(self, workspace_id) -> dict:
        return {'verified': False, 'masked_number': None}

    def self_contact_name(self) -> Optional[str]:
        """Placeholder display name the extension gives a visitor's own
        contact row; None when there is no such thing."""
        return None

    # --- limits ------------------------------------------------------------
    def cap_denial(self, resource: str):
        """(json_body, status) when a per-workspace cap is reached, else None."""
        return None

    # --- Agent Assist ------------------------------------------------------
    def coach_in_demo(self) -> bool:
        """Whether the coach runs for hosted visitors. It is billed per
        minute, so a hosted build says yes only with its own limits on."""
        return False

    def coach_start_denial(self, workspace_id, call_sid: str):
        """(json_body, status) when this workspace may not start the coach
        on this call right now, else None. Asked before every start, also a
        second one on the same call (off and on again, a change of mode, a
        new agent after a handoff): counting a call once is the
        implementation's to do, by ``call_sid``."""
        return None

    def assist_default_mode(self) -> Optional[str]:
        """The coach mode a workspace that never chose one starts calls in;
        None for the product's own default."""
        return None

    # --- config / lifecycle ----------------------------------------------
    def runtime_extras(self) -> dict:
        return {}

    def on_boot(self, app) -> None:
        return None


hooks: HostedHooks = HostedHooks()


def register(impl: HostedHooks) -> None:
    global hooks
    impl.active = True
    hooks = impl
    logger.warning("[hosted] extension registered: %s", type(impl).__name__)


def install_extension(app) -> bool:
    """Import and install the private extension if it is present on the
    Python path (the operator overlay mounts it next to ``app``)."""
    try:
        import callcenter_demo  # type: ignore
    except ModuleNotFoundError as exc:
        # Absent package = the public build. Anything else (the extension
        # is present but one of its own imports failed) must surface: a hosted
        # deployment that silently starts without its extension would run
        # with the public defaults, i.e. without the visitor protections.
        if exc.name == 'callcenter_demo':
            return False
        raise
    install = getattr(callcenter_demo, 'install', None)
    if install is None:
        # A folder named callcenter_demo with no package in it imports as an
        # empty namespace package. Docker leaves exactly that behind: the
        # operator overlay's bind mount creates an empty mount point under
        # ./backend, which stays after the overlay is switched off. It is
        # not an extension; run as the public build.
        logger.warning(
            "[hosted] %s is not an extension (no install()); running the public build",
            list(getattr(callcenter_demo, '__path__', [])) or 'callcenter_demo',
        )
        return False
    install(app)
    return True
