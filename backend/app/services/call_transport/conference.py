"""Conference transport.

This file is the home for conference-specific logic. Most public functions
here delegate to helpers in `queue_dispatch.py`, `signalwire_api.py`,
`call_control.py`, and `coach.py`.

Callsites go through `call_transport.__init__`, so another transport could
be added without touching them.
"""

import logging
from typing import Any, Dict, Optional

from .base import Capability, PER_LEG_BASE

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Ingress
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
    """Conference-mode ingress: delegates to
    ``queue_dispatch.enqueue_and_build_swml``, which implements the full
    conference lifecycle (Conference row creation, Redis enqueue,
    immediate-dispatch attempt, and caller-leg SWML: a ``transfer`` into
    the SWML hold cycle, which owns announcements and the hold timeout,
    whether or not an agent was dispatched; the agent's Answer brings the
    caller into the conference).
    """
    from app.services.queue_dispatch import enqueue_and_build_swml
    return enqueue_and_build_swml(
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
# Agent assignment notification
# ---------------------------------------------------------------------------

def notify_assigned_agent(*, call, agent, conference_name: str,
                          queue_slug: str,
                          context: Optional[Dict[str, Any]] = None) -> bool:
    """Conference-mode agent notification: delegates to
    ``queue_dispatch.emit_call_assignment_to_agent``, which emits the
    Socket.IO ``call_assignment`` event. The caller-side pre-join
    announcement rides the caller's own SWML (entry greeting or hold-cycle
    join document), not REST play.
    """
    from app.services.queue_dispatch import emit_call_assignment_to_agent
    return emit_call_assignment_to_agent(
        call=call, agent=agent, conference_name=conference_name,
        queue_slug=queue_slug, context=context,
    )


# ---------------------------------------------------------------------------
# Per-call operations
# ---------------------------------------------------------------------------

# Hold is the same in both transports: call_transport.hold_caller.


def attach_sidecar(*, call, agent, mode: str, queue_slug: str = '',
                   base_url: str = '') -> None:
    """Attach AI Coach sidecar: a per-leg verb, transport-agnostic.

    Delegates to ``app.services.coach.attach_sidecar_to_call``, which
    operates on the caller's call_id regardless of transport.
    """
    from app.services.coach import attach_sidecar_to_call
    attach_sidecar_to_call(
        call=call, agent=agent, mode=mode,
        queue_slug=queue_slug, base_url=base_url,
    )


def detach_sidecar(call) -> None:
    """Detach sidecar: per-leg, same as attach."""
    from app.services.coach import detach_sidecar_from_call
    detach_sidecar_from_call(call=call)


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------

def capabilities(call) -> set:
    """Capabilities supported on a conference-mode call.

    Hold is music on the caller's leg (call_hold.py).
    """
    return PER_LEG_BASE | {
        Capability.HOLD,
        Capability.UNHOLD,
        Capability.MONITOR_LISTEN,
        Capability.WHISPER,
        Capability.BARGE,
        Capability.TAKEOVER,
        Capability.TRANSFER,
    }
