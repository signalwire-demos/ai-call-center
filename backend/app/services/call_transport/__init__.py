"""Call transport abstraction.

Every per-call operation that *might* differ between transports goes through
this module. Anything outside `call_transport/` should not reference
conference primitives directly; it should call through the public API here,
which dispatches on `call.transport`.

One transport today: 'conference': the caller in the interaction-{sid}
conference, the agent joins, and multi-party (whisper / barge / monitor)
works. Call rows that say 'bridge' (an earlier two-leg transport) are
served as conference.
"""

import logging
from typing import Any, Dict, Optional

from .base import Capability  # re-export for callers


logger = logging.getLogger(__name__)

# Lazy imports inside functions to avoid circular-import problems with
# models/services at app startup. The conference impl pulls in Conference,
# Call, signalwire_api, etc., all of which sometimes import services back.


# ---------------------------------------------------------------------------
# Ingress (called from queues.py /route + /direct-inbound)
# ---------------------------------------------------------------------------

def build_ingress_swml(
    *,
    call,
    queue_slug: str,
    context: Dict[str, Any],
    base_url: str,
    routing_strategy: str = 'round_robin',
    caller_language: str = 'en-US',
    agent_languages: Optional[Dict[str, Any]] = None,
    skill_levels: Optional[Dict[str, Any]] = None,
    priority: int = 5,
    start_live_transcribe: bool = True,
) -> Dict[str, Any]:
    """Build the SWML that handles a caller arriving at a queue.

    Queue the caller and put them in the SWML hold cycle (announcements,
    hold timeout), offering the call at once if an agent is free. The
    caller joins the interaction-{sid} conference when the agent answers:
    the Answer moves them, or their next hold-cycle fetch does if that
    move fails.
    """
    from . import conference as _impl

    # The queue timeline is transport-independent: keep it out of the
    # implementation.
    try:
        from app import db
        from app.services.interaction_timeline import record_queue_entered
        record_queue_entered(
            call,
            queue_slug,
            priority=priority,
            routing_strategy=routing_strategy,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.warning(
            "Queue timeline entry failed for call %s: %s",
            call.id, exc,
        )

    return _impl.build_ingress_swml(
        call=call,
        queue_slug=queue_slug,
        context=context,
        base_url=base_url,
        routing_strategy=routing_strategy,
        caller_language=caller_language,
        agent_languages=agent_languages,
        skill_levels=skill_levels,
        priority=priority,
        start_live_transcribe=start_live_transcribe,
    )


# ---------------------------------------------------------------------------
# Agent assignment + caller-leg announcement
# ---------------------------------------------------------------------------

def notify_assigned_agent(*, call, agent, conference_name: str, queue_slug: str,
                          context: Optional[Dict[str, Any]] = None) -> bool:
    """Tell the agent's frontend they have an incoming call.

    The Socket.IO `call_assignment` event is the offer: it pops the banner,
    and the agent's Answer dials their line into the conference.
    """
    impl = _impl_for(call)
    return impl.notify_assigned_agent(
        call=call, agent=agent, conference_name=conference_name,
        queue_slug=queue_slug, context=context,
    )


# ---------------------------------------------------------------------------
# Per-call operations (hold / record / sidecar / transcription)
#
# Most of these are per-call: they operate on call legs, not on the
# conference. We surface them here anyway so callers go through a single
# import path, and so a transport can override one without callsite
# changes.
#
# REST audio into a live leg works (``calling.play`` needs a control_id), so
# hold and the agent's Say play on the caller's leg.
# ---------------------------------------------------------------------------

def hold_caller(call, *, by_agent) -> Any:
    """Place the caller on hold: hold music on their leg
    (app/services/call_hold.py). The agent's browser silences its own leg;
    SignalWire has no hold command for a call leg."""
    from app.services.call_hold import place_on_hold
    return place_on_hold(call, by_agent)


def unhold_caller(call, *, by_agent=None) -> Any:
    """Resume from hold: stop the music. Inverse of `hold_caller`."""
    from app.services.call_hold import resume
    return resume(call)


def attach_sidecar(call, agent, *, mode: str, queue_slug: str = '',
                   base_url: str = '') -> None:
    """Attach the AI Coach sidecar to the caller leg with the given mode.

    Per-leg verb.
    """
    impl = _impl_for(call)
    return impl.attach_sidecar(
        call=call, agent=agent, mode=mode,
        queue_slug=queue_slug, base_url=base_url,
    )


def detach_sidecar(call) -> None:
    """Detach the sidecar from the caller leg. Per-leg."""
    impl = _impl_for(call)
    return impl.detach_sidecar(call)


# ---------------------------------------------------------------------------
# Capabilities, for UI gating
# ---------------------------------------------------------------------------

def capabilities(call) -> set:
    """Return the set of `Capability` values supported for this call.

    UI surfaces consume this via the `useCallCapabilities(call)` hook on the
    frontend. Buttons whose capability isn't in the set hide.
    """
    impl = _impl_for(call)
    return impl.capabilities(call)


# ---------------------------------------------------------------------------
# Internal: dispatch helpers
# ---------------------------------------------------------------------------

def _impl_for(call):
    """The transport implementation for this Call: conference, the one there
    is. A row from the removed bridge transport is served as conference."""
    from . import conference as _conf
    return _conf
