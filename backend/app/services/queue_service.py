"""
Queue Management Service for Call Center
Handles call queuing, agent availability, and call distribution
"""

from typing import Optional, List, Dict, Any
from contextlib import contextmanager
import contextvars
import json
import logging
from datetime import datetime, timedelta
from dataclasses import dataclass
import redis

logger = logging.getLogger(__name__)


@dataclass
class QueuedCall:
    """Represents a call in queue"""
    call_id: str
    queue_id: str
    priority: int
    context: Dict[str, Any]
    enqueued_at: datetime
    caller_number: str
    caller_name: Optional[str] = None


# How far down a queue push-dispatch looks for a call this agent can take.
# Deep enough that one ineligible caller cannot block the queue, shallow
# enough that going available is not a scan of everything waiting.
PUSH_DISPATCH_SCAN_DEPTH = 10


def agent_id_repr(agent_user):
    return getattr(agent_user, 'id', '?')


# Agents made Available inside dispatch_held(): their push-dispatch claims a
# waiting caller with its own commit or rollback on the shared session, which
# would end the holder's transaction (a teardown's) early. They're collected
# here instead, for the holder to dispatch once its commit is done.
_held_dispatch = contextvars.ContextVar('held_dispatch', default=None)


@contextmanager
def dispatch_held():
    """Collect, rather than dispatch, the agents set_agent_status makes
    Available inside the block; yields the list of their ids."""
    held = []
    token = _held_dispatch.set(held)
    try:
        yield held
    finally:
        _held_dispatch.reset(token)


class QueueService:
    """Service for managing call queues and agent availability.

    Tenancy: queue state is keyed by slug, and slugs repeat across
    workspaces (every visitor gets sales/support/billing clones), so the
    slug-keyed keys (the parked-call zset, the agent-activation set and
    the round-robin cursor) carry a ``ws:{workspace_id}:`` prefix.
    Construct with the workspace that owns the queues being touched
    (usually ``call.workspace_id`` or ``queue.workspace_id``); ``None``
    resolves to the default workspace, which in clone-and-own is the whole
    deployment. Agent-status keys (``agent:{id}``, ``agents:{status}``,
    ``agent_last_assigned:{id}``), decline cooldowns and the call-sid data
    key stay unprefixed: their identifiers are globally unique.
    """

    def __init__(self, redis_client: redis.Redis, workspace_id=None):
        self.redis = redis_client
        self.workspace_id = workspace_id
        self.queue_prefix = "queue:"
        self.agent_prefix = "agent:"
        self.call_prefix = "call:"

    def _ws_queue_key(self, queue_id: str, workspace_id=None) -> str:
        from app.services.ws_rooms import ws_key
        return ws_key(
            workspace_id if workspace_id is not None else self.workspace_id,
            f"{self.queue_prefix}{queue_id}",
        )

    def _ws_agents_key(self, queue_slug: str, workspace_id=None) -> str:
        from app.services.ws_rooms import ws_key
        return ws_key(
            workspace_id if workspace_id is not None else self.workspace_id,
            f"queue_agents:{queue_slug}",
        )

    def _ws_rr_key(self, queue_slug: str) -> str:
        from app.services.ws_rooms import ws_key
        return ws_key(self.workspace_id, f"round_robin:{queue_slug}")

    def enqueue_call(
        self,
        call_id: str,
        queue_id: str,
        priority: int = 5,
        context: Optional[Dict[str, Any]] = None,
        caller_info: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """
        Add a call to the specified queue

        Args:
            call_id: Unique identifier for the call
            queue_id: Queue to add the call to (sales, support, billing)
            priority: Priority level, 1 (most urgent) to 10
            context: Additional context from AI agents
            caller_info: Caller information (number, name, etc.)

        Returns:
            Queue position and estimated wait time
        """
        queue_key = self._ws_queue_key(queue_id)

        # The wait clock is time spent waiting for a person, every queue stay
        # summed (interaction_timeline.queue_wait: the hold cap's clock, and
        # the one the queue list ticks). It is not the call's age, which
        # counts the AI conversation and any time talking to an agent, and
        # would show a caller who spent three minutes with the AI a
        # three-minute wait the moment they reached the queue. ``enqueued_at`` is set back
        # by what they have already waited, so ``now - enqueued_at`` is that
        # clock while the entry stays queued, and a re-enqueue (a return to
        # the queue, a hold-loop retry) can't restart it.
        waited = 0
        try:
            from app.models import Call
            from app.services.interaction_timeline import queue_waited_seconds
            existing = Call.find_by_sid(call_id) if call_id else None
            if existing:
                waited = queue_waited_seconds(existing) or 0
        except Exception:
            # Don't fail enqueue on a DB lookup blip: a clock starting now
            # is graceful degradation, not a correctness break.
            pass
        enqueued_at = datetime.utcnow() - timedelta(seconds=waited)

        # Create call data
        call_data = {
            "call_id": call_id,
            "queue_id": queue_id,
            "priority": priority,
            "context": context or {},
            "caller_info": caller_info or {},
            # Not the moment of this enqueue: see the wait clock above.
            "enqueued_at": enqueued_at.isoformat(),
        }

        # Score: priority first (1, the most urgent, sorts first in ZRANGE),
        # then arrival, so callers of one priority wait in order. A caller
        # put back in the queue (a declined offer, Return
        # to queue) arrives by the time they've already waited, unless the
        # queue sends them to the back (requeue_keeps_place).
        arrived = enqueued_at if self._requeue_keeps_place(queue_id) else datetime.utcnow()
        score = priority * 1000000 + arrived.timestamp()

        # In place of any entry the call already has (a hold-loop retry, a
        # return), in one step: removed and then added separately, two
        # enqueues of one call at once would leave it in the queue twice.
        self.redis.eval(self._REPLACE_CALL_LUA, 1, queue_key, call_id, repr(score), json.dumps(call_data))

        # Store call data separately for quick access
        call_key = f"{self.call_prefix}{call_id}"
        self.redis.setex(call_key, 3600, json.dumps(call_data))  # Expire after 1 hour

        # Get queue position and estimate wait time
        position = self._get_queue_position(queue_id, call_id)
        estimated_wait = self._estimate_wait_time(queue_id, position)

        # Log queue event
        logger.info(f"Call {call_id} enqueued to {queue_id} with priority {priority}")

        return {
            "queue_id": queue_id,
            "position": position,
            "estimated_wait_seconds": estimated_wait,
            "queue_depth": self.get_queue_depth(queue_id)
        }

    def get_queue_status(self, queue_id: str) -> Dict[str, Any]:
        """
        Get current status of a queue

        Args:
            queue_id: Queue to check

        Returns:
            Queue statistics
        """
        queue_key = self._ws_queue_key(queue_id)

        # Get all calls in queue
        calls = self.redis.zrange(queue_key, 0, -1, withscores=True)

        if not calls:
            return {
                "queue_id": queue_id,
                "depth": 0,
                "average_wait_seconds": 0,
                "longest_wait_seconds": 0,
                "calls": []
            }

        # Calculate statistics
        now = datetime.utcnow()
        wait_times = []
        call_details = []

        for call_str, score in calls:
            call_data = json.loads(call_str)
            enqueued_at = datetime.fromisoformat(call_data["enqueued_at"])
            wait_time = (now - enqueued_at).total_seconds()
            wait_times.append(wait_time)

            call_details.append({
                "call_id": call_data["call_id"],
                "priority": call_data["priority"],
                "wait_time_seconds": wait_time,
                "caller_name": call_data.get("caller_info", {}).get("name")
            })

        return {
            "queue_id": queue_id,
            "depth": len(calls),
            "average_wait_seconds": sum(wait_times) / len(wait_times),
            "longest_wait_seconds": max(wait_times),
            "calls": call_details
        }

    def get_queue_depth(self, queue_id: str) -> int:
        """Get the number of calls in queue"""
        queue_key = self._ws_queue_key(queue_id)
        return self.redis.zcard(queue_key)

    def set_agent_status(
        self,
        agent_id: str,
        status: str,
        current_call_id: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        """
        Update agent status

        Args:
            agent_id: Agent identifier
            status: New status (available, busy, break, offline)
            current_call_id: Current call if busy
            reason: Why, for the agent's tabs (agent_presence.announce)
        """
        agent_key = f"{self.agent_prefix}{agent_id}"

        # Detect transition into 'available' so we can push-dispatch a waiting
        # call instead of waiting for the caller's next hold-cycle fetch to
        # retry dispatch (up to ~25 s of avoidable lag).
        previous_status: Optional[str] = None
        existing = self.get_agent_status(agent_id)
        if existing:
            previous_status = existing.get('status')

        agent_data = {
            "agent_id": agent_id,
            "status": status,
            "current_call_id": current_call_id,
            "last_status_change": datetime.utcnow().isoformat()
        }

        self.redis.setex(agent_key, 28800, json.dumps(agent_data))  # Expire after 8 hours

        # Update agent set for the status
        status_key = f"agents:{status}"
        self.redis.sadd(status_key, agent_id)

        # Remove from other status sets
        for other_status in ["available", "busy", "after-call", "break", "offline"]:
            if other_status != status:
                self.redis.srem(f"agents:{other_status}", agent_id)

        # FIFO routing reads ``agent_last_assigned:<agent_id>`` to pick the
        # longest-idle agent; without this stamp every FIFO pick would see
        # None and fall back to the first available agent (by id). Stamp it
        # whenever an agent goes busy, with the same 8h TTL as the agent
        # status so abandoned keys don't accumulate.
        if status == 'busy':
            try:
                ts_key = f"agent_last_assigned:{agent_id}"
                self.redis.setex(ts_key, 28800, str(datetime.utcnow().timestamp()))
            except Exception as e:
                # Don't fail the status write: FIFO degrading to non-fair
                # selection is preferable to losing the busy mark.
                logger.warning(
                    f"set_agent_status: failed to stamp agent_last_assigned "
                    f"for {agent_id}: {e}"
                )

        logger.info(f"Agent {agent_id} status changed to {status}")

        # Every change reaches all of the agent's tabs and their workspace's
        # screens, whoever made it (dispatch, a call's end, another tab).
        from app.services.agent_presence import announce
        announce(agent_id, status, reason)

        # Push-dispatch on transition into 'available'. The caller waits in
        # the hold cycle, so this just offers the call to the agent: their
        # banner pops, and their Answer brings the caller into the
        # conference. Sub-second from go-available to ring. Best-effort:
        # failures here must never break the status write above.
        if status == 'available' and previous_status != 'available':
            try:
                self._rehydrate_queue_activations(agent_id)
            except Exception as e:
                logger.warning(
                    f"Queue-activation rehydrate for agent {agent_id} failed: {e}"
                )
            held = _held_dispatch.get()
            if held is not None:
                held.append(agent_id)
                return
            try:
                self._push_dispatch_waiting_call(agent_id)
            except Exception as e:
                logger.warning(
                    f"Push-dispatch on agent {agent_id} available failed: {e}"
                )

    def _rehydrate_queue_activations(self, agent_id: str) -> None:
        """Re-assert this agent's ``queue_agents:{slug}`` memberships from
        the DB before dispatch consults them.

        Redis is the runtime routing source, but it loses state (restart,
        demo-reset FLUSHDB) while ``QueueAgentAssignment.is_activated``
        survives. The UI checkbox (DB-backed) then shows a queue on that
        routing (Redis-backed) treats as off, and with no all-agents
        fallback the agent's calls hold forever. Healing on the available
        transition closes the skew at exactly the moment the agent starts
        expecting calls.
        """
        from app.models.queue import QueueAgentAssignment
        try:
            uid = int(agent_id)
        except (TypeError, ValueError):
            return
        assignments = (
            QueueAgentAssignment.query
            .filter_by(user_id=uid, is_activated=True)
            .all()
        )
        for assignment in assignments:
            queue = getattr(assignment, 'queue', None)
            if queue is None or not queue.slug:
                continue
            # Key by the queue row's workspace: the assignment's queue and
            # agent always share one, but the row is the authority.
            self.redis.sadd(
                self._ws_agents_key(queue.slug, queue.workspace_id), str(uid)
            )

    # ---- decline cooldown ---------------------------------------------
    # When an agent declines an assignment, we re-queue the call and free
    # the agent. Without a cooldown, the freshly-available agent
    # immediately gets push-dispatched to the same call (when they're the
    # only available agent), which pops their banner again, in an endless
    # decline loop. Track recently-declined (agent_id, call_sid) pairs with
    # a short TTL so push-dispatch skips them.
    _DECLINE_COOLDOWN_SECONDS = 60

    def mark_decline(self, agent_id: str, call_sid: str) -> None:
        """Record that this agent just declined this call. Push-dispatch
        will skip them for this call until the cooldown expires."""
        if not (agent_id and call_sid):
            return
        try:
            self.redis.setex(
                f"decline_cooldown:{agent_id}:{call_sid}",
                self._DECLINE_COOLDOWN_SECONDS,
                '1',
            )
        except Exception as e:
            logger.warning(f"mark_decline({agent_id}, {call_sid}) failed: {e}")

    # Atomic "available -> busy on this call", and back. Dispatch checks a
    # snapshot of who is available; two dispatches running at once (two
    # offers declined or expired together, a transfer and a dispatch) could
    # each hand the same agent a different call.
    _RESERVE_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, data = pcall(cjson.decode, raw)
if not ok or type(data) ~= 'table' or data['status'] ~= 'available' then return 0 end
data['status'] = 'busy'
data['current_call_id'] = ARGV[1]
data['last_status_change'] = ARGV[2]
redis.call('SETEX', KEYS[1], 28800, cjson.encode(data))
return 1
"""
    _UNRESERVE_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local ok, data = pcall(cjson.decode, raw)
if not ok or type(data) ~= 'table' or data['status'] ~= 'busy' or data['current_call_id'] ~= ARGV[1] then return 0 end
data['status'] = 'available'
data['current_call_id'] = cjson.null
data['last_status_change'] = ARGV[2]
redis.call('SETEX', KEYS[1], 28800, cjson.encode(data))
return 1
"""

    def reserve_agent(self, agent_id, call_sid) -> bool:
        """Mark ``agent_id`` busy on ``call_sid`` if, and only if, they are
        available right now, and no backup or escalation ring is waiting
        on them. Returns whether they were."""
        from app.services.call_offers import ringing
        if ringing(agent_id):
            return False
        key = f"{self.agent_prefix}{agent_id}"
        # The status record expires (8 h with no change) while the pool's
        # membership doesn't, and presence reads a member with no record as
        # available (agent_presence._status_in): such an agent would show
        # Available and be refused every call. Recreate the record; NX
        # never replaces one that exists, so the script still decides.
        try:
            if self.redis.sismember('agents:available', str(agent_id)):
                self.redis.set(key, json.dumps({
                    'agent_id': str(agent_id),
                    'status': 'available',
                    'current_call_id': None,
                    'last_status_change': datetime.utcnow().isoformat(),
                }), ex=28800, nx=True)
        except Exception as e:
            logger.warning(f"reserve_agent({agent_id}): could not restore an expired status: {e}")
        try:
            reserved = self.redis.eval(self._RESERVE_LUA, 1, key, call_sid, datetime.utcnow().isoformat())
        except Exception as e:
            # No atomic check possible (Redis error): dispatch without a
            # reservation rather than not at all.
            logger.warning(f"reserve_agent({agent_id}): {e}; dispatching without a reservation")
            return True
        if not reserved:
            return False
        # The status sets and the FIFO stamp follow the key (idempotent).
        self.set_agent_status(str(agent_id), 'busy', current_call_id=call_sid)
        return True

    def unreserve_agent(self, agent_id, call_sid) -> None:
        """Undo ``reserve_agent`` (the call was claimed by someone else),
        quietly: not a transition that should trigger another dispatch."""
        key = f"{self.agent_prefix}{agent_id}"
        try:
            if self.redis.eval(self._UNRESERVE_LUA, 1, key, call_sid, datetime.utcnow().isoformat()):
                self.redis.sadd('agents:available', str(agent_id))
                self.redis.srem('agents:busy', str(agent_id))
                # The reservation announced busy; say it's undone.
                from app.services.agent_presence import announce
                announce(agent_id, 'available')
        except Exception as e:
            logger.warning(f"unreserve_agent({agent_id}): {e}")

    def has_recently_declined(self, agent_id: str, call_sid: str) -> bool:
        """Was (agent_id, call_sid) recently declined? Used by
        push-dispatch to skip recently-declined pairings."""
        if not (agent_id and call_sid):
            return False
        try:
            return bool(self.redis.exists(f"decline_cooldown:{agent_id}:{call_sid}"))
        except Exception:
            return False

    def _agent_may_take_call(self, agent_user, call, call_data, slug) -> bool:
        """Whether this agent can be handed this specific queued call.

        Language policy asked from the agent's side: dispatch at arrival asks
        "may I give this call to a mismatched agent?", and here an agent has
        just gone available and we ask it about a call already queued. Both
        must agree, or a policy that held out at arrival hands the call to the
        first mismatched agent seconds later.

        Anything unexpected answers True: a policy check must never be the
        reason a caller is not connected.
        """
        try:
            from datetime import datetime
            from app.models import Queue as QueueModel
            from app.services.call_language import (
                language_fallback_allowed, derive_call_language,
            )
            from app.tenancy import DEFAULT_WORKSPACE_ID

            caller_language = derive_call_language(call)
            spoken = agent_user.languages or []
            if not caller_language or not spoken or caller_language in spoken:
                return True

            queue_row = QueueModel.query.filter_by(
                slug=slug,
                workspace_id=call.workspace_id or DEFAULT_WORKSPACE_ID,
            ).first()
            waited = None
            stamped = call_data.get('enqueued_at')
            if stamped:
                try:
                    waited = (
                        datetime.utcnow()
                        - datetime.fromisoformat(str(stamped))
                    ).total_seconds()
                except Exception:
                    waited = None
            if language_fallback_allowed(queue_row, waited_seconds=waited,
                                         caller_language=caller_language):
                return True
            logger.info(
                f"Push-dispatch: agent {agent_id_repr(agent_user)} does not "
                f"speak {caller_language} and queue '{slug}' policy says keep "
                f"waiting: call {call.signalwire_call_sid} stays queued"
            )
            return False
        except Exception as e:
            logger.warning(
                f"Push-dispatch: eligibility check failed (dispatching "
                f"anyway): {e}"
            )
            return True

    def _push_dispatch_waiting_call(self, agent_id: str) -> None:
        """Notify ``agent_id`` about the oldest waiting call in any queue
        they're activated for. The caller holds in the hold cycle; the
        agent's Answer on the call-assignment banner brings them in.

        No-op if the agent isn't activated for any queue, no calls are
        waiting, or the agent doesn't have a Call Fabric subscriber address
        the system can dial via the AGENT_CONFERENCE_RESOURCE, or has no
        browser open to take it (agent_sockets).
        """
        if not self._reachable([agent_id]):
            return
        # Resolve the agent user first: their workspace bounds everything
        # below: the activation scan, the Queue/Call lookups and the
        # queue keys all stay inside ``ws:{agent's workspace}:``. Scanning
        # the bare ``queue_agents:*`` namespace would sweep every
        # workspace's activation sets and dispatch across tenants.
        try:
            from app.models import User
            from app.tenancy import DEFAULT_WORKSPACE_ID
        except Exception as e:
            logger.error(f"Push-dispatch: failed to import User: {e}")
            return
        # Unscoped by id: this agent is known (they just changed status), and
        # everything below is bounded by their workspace. Scoped, the lookup
        # would miss platform users (workspace NULL, the clone-and-own
        # agents) whenever it runs inside a call's workspace_context (a
        # survival check, a transfer offer, a timeout), and those agents
        # would never be pushed the next waiting call.
        try:
            agent_user = (User.query.execution_options(workspace_bypass=True)
                          .filter_by(id=int(agent_id)).first())
        except (ValueError, TypeError):
            agent_user = None
        if not agent_user:
            logger.warning(f"Push-dispatch: agent {agent_id} not in DB; skipping")
            return
        agent_ws_id = agent_user.workspace_id

        # Find queues this agent is activated for, within their workspace.
        activation_prefix = self._ws_agents_key('', agent_ws_id)
        activated_queues = []
        for raw_key in self.redis.scan_iter(f"{activation_prefix}*"):
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            slug = key[len(activation_prefix):]
            if slug and self.redis.sismember(key, agent_id):
                activated_queues.append(slug)
        if not activated_queues:
            return

        for slug in activated_queues:
            queue_key = self._ws_queue_key(slug, agent_ws_id)
            candidates = self.redis.zrange(queue_key, 0, PUSH_DISPATCH_SCAN_DEPTH - 1)
            if not candidates:
                continue

            try:
                from app import db
                from app.models import Call
                from app.services.queue_dispatch import emit_call_assignment_to_agent
            except Exception as e:
                logger.error(f"Push-dispatch: failed to import deps: {e}")
                return

            # Look past the head. A caller this agent cannot take (one they
            # declined, or a language the queue policy says to hold for) must
            # not park everyone queued behind them. An English agent idle
            # while an English caller waits behind a Spanish one is
            # head-of-line blocking, not a routing policy. Order among
            # eligible callers is preserved: the scan runs in queue order and
            # takes the first that qualifies.
            call = None
            call_sid = None
            for raw in candidates:
                try:
                    parsed = json.loads(
                        raw.decode() if isinstance(raw, bytes) else raw
                    )
                except Exception:
                    continue
                sid = parsed.get('call_id')
                if not sid:
                    continue
                if self.has_recently_declined(agent_id, sid):
                    logger.info(
                        f"Push-dispatch: agent {agent_id} recently declined "
                        f"call {sid}; looking further down the queue"
                    )
                    continue
                candidate = Call.find_by_sid(sid)
                if not candidate:
                    logger.warning(f"Push-dispatch: call {sid} not in DB; skipping")
                    continue
                # An entry left behind by a call that already ended (a return
                # or hangup that never dequeued) would stop dispatch here:
                # the claim below fails on it and returns, so every caller
                # behind it would wait while agents sit free. Drop it and go on.
                if candidate.ended_at is not None or candidate.status in Call.TERMINAL_STATUSES:
                    logger.warning(f"Push-dispatch: call {sid} has ended; removing it from the queue")
                    self.remove_call_from_all_queues(sid)
                    continue
                # A caller who hung up while holding (stopped fetching the
                # hold cycle) is closed here, not offered: an agent would
                # connect to nobody (app/services/caller_presence).
                from app.services import caller_presence
                if caller_presence.silent_in_hold(candidate):
                    caller_presence.caller_gone(candidate, 'stopped holding before being offered')
                    continue
                # Belt-and-braces: the zset was read from the agent's
                # workspace prefix, but never bridge a call whose row says it
                # belongs elsewhere (stale/quarantined entries).
                if (candidate.workspace_id or DEFAULT_WORKSPACE_ID) != (
                    agent_ws_id or DEFAULT_WORKSPACE_ID
                ):
                    logger.warning(
                        f"Push-dispatch: call {sid} workspace "
                        f"{candidate.workspace_id} != agent workspace "
                        f"{agent_ws_id}; skipping"
                    )
                    continue
                # The claim below takes only an unassigned caller nobody is
                # releasing. An entry it can never take (left by a Take, or an
                # ingress fetch, that re-queued an assigned call) would stop
                # dispatch here for every caller behind it, for as long as that
                # call lasts.
                if candidate.assigned_agent_id is not None or candidate.end_reason is not None:
                    db.session.refresh(candidate)
                if candidate.assigned_agent_id is not None:
                    logger.warning(
                        f"Push-dispatch: call {sid} is already with agent "
                        f"{candidate.assigned_agent_id}; removing its queue entry"
                    )
                    self.remove_call_from_all_queues(sid)
                    continue
                if candidate.end_reason is not None:
                    continue    # released at the hold cap; the release dequeues it
                if not self._agent_may_take_call(agent_user, candidate, parsed, slug):
                    continue
                if not agent_user.signalwire_address:
                    logger.warning(
                        f"Push-dispatch: agent {agent_id} has no signalwire_address; "
                        f"cannot dial. Skipping."
                    )
                    return
                claimed = self._claim_waiting_call(agent_id, agent_user, candidate, sid)
                if claimed is None:
                    return
                if claimed:
                    call, call_sid = candidate, sid
                    break
                # Another dispatch took this caller first: the next in line.

            if call is None:
                continue

            # Conference name is deterministic, set by /direct-inbound.
            conference_name = call.conference_name or f"interaction-{call_sid}"

            # Mark agent busy on this specific call so other transitions don't
            # also try to dispatch them.
            try:
                self.set_agent_status(agent_id, 'busy', current_call_id=call_sid)
            except Exception as e:
                logger.warning(f"Push-dispatch: set_agent_status to busy failed: {e}")

            # Remove from queue zset: they're no longer waiting.
            try:
                self.remove_call_from_all_queues(call_sid)
            except Exception as e:
                logger.warning(f"Push-dispatch: remove from queue failed: {e}")

            # Parse context for the banner (best-effort)
            context = {}
            try:
                if call.ai_context:
                    context = json.loads(call.ai_context)
            except Exception:
                context = {}

            emit_call_assignment_to_agent(
                call=call,
                agent=agent_user,
                conference_name=conference_name,
                queue_slug=slug,
                context=context,
            )
            logger.info(
                f"Push-dispatched call {call_sid} (queue={slug}) → "
                f"agent {agent_id} via conference {conference_name}"
            )
            return  # one dispatch per available transition

    def _claim_waiting_call(self, agent_id: str, agent_user, call, call_sid: str):
        """Push-dispatch's claim of ``call`` for ``agent_id``. True when
        claimed; False when another dispatch claimed the caller first (the
        next caller in line can still go to this agent); None when the agent
        was given another call or the database failed (stop).

        Two parallel push-dispatches (two agents going Available at once)
        can both read the same waiting call; without a claim both would
        write ``assigned_agent_id`` and fire ``call_assignment`` banners,
        and the loser's Take would fail with "assigned to another agent".
        ``UPDATE calls SET assigned_agent_id=... WHERE id=... AND
        assigned_agent_id IS NULL`` is atomic in Postgres: one claim wins, the
        other gets no row and stops before its banner.
        """
        from datetime import datetime
        from sqlalchemy import text
        from app import db
        from app.models.call import live_call_claim_guard

        # Reserve the agent first, atomically (reserve_agent): another
        # dispatch may have just given them a different call.
        if not self.reserve_agent(agent_id, call_sid):
            logger.info(f"Push-dispatch: agent {agent_id} was given another call first")
            return None

        try:
            claim_at = datetime.utcnow()
            _guard_sql, _guard_binds = live_call_claim_guard()
            claim = db.session.execute(
                text(
                    "UPDATE calls "
                    "SET assigned_agent_id = :uid, assigned_at = :ts, status = 'assigned' "
                    "WHERE id = :id AND assigned_agent_id IS NULL "
                    + _guard_sql +
                    "RETURNING id"
                ),
                {
                    'uid': agent_user.id,
                    'ts': claim_at,
                    'id': call.id,
                    **_guard_binds,
                },
            )
            if not claim.fetchone():
                # Lost the race: another dispatch claimed this caller. No
                # banner, and the agent isn't marked busy.
                self.unreserve_agent(agent_id, call_sid)
                db.session.rollback()
                logger.info(
                    f"Push-dispatch: lost race on call {call_sid}; "
                    f"agent {agent_id} goes on to the next caller"
                )
                return False
            # Same language-fallback wire as immediate dispatch. A caller who
            # waited is more likely to need it, not less: waiting is what
            # happens when nobody who speaks their language was free.
            try:
                from app.services.call_language import flag_translation_if_mismatched
                flag_translation_if_mismatched(call, agent_user)
            except Exception as e:
                logger.warning(
                    f"Push-dispatch: translation flag failed on call "
                    f"{call_sid} (non-fatal): {e}"
                )
            from app.services.interaction_timeline import best_effort, record_queue_offered
            best_effort(record_queue_offered, call, agent_user.id, claim_at)
            db.session.commit()
            # Refresh the in-memory call object so downstream emit reads
            # the latest assigned_agent_id / status fields.
            db.session.refresh(call)
        except Exception as e:
            logger.error(f"Push-dispatch: DB update failed for call {call_sid}: {e}")
            db.session.rollback()
            self.unreserve_agent(agent_id, call_sid)
            return None
        return True

    def get_agent_status(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Get current agent status"""
        agent_key = f"{self.agent_prefix}{agent_id}"
        try:
            data = self.redis.get(agent_key)
            if data:
                return json.loads(data)
        except redis.exceptions.ResponseError:
            # Key exists but is the wrong type (a HASH from older code): delete it and return None
            self.redis.delete(agent_key)
            logger.warning(f"Deleted stale agent key with wrong type: {agent_key}")
        return None

    def get_available_agents(self, queue_slug: Optional[str] = None) -> List[str]:
        """
        Get list of available agents, optionally filtered by queue activation.

        Args:
            queue_slug: Optional queue slug to filter by activated agents

        Returns:
            Sorted list of available agent ID strings
        """
        available = self.redis.smembers("agents:available")

        if not queue_slug:
            return self._reachable(sorted(list(available)))

        # Only agents who activated this queue are candidates. No fallback
        # to the full available pool: that would override the queue-
        # activation contract (agents getting calls for queues they never
        # opted into), and under workspace tenancy it would be a
        # cross-tenant mis-route. No activated agents means an empty list;
        # the caller's no-agent path (hold / AI fallback) handles it.
        # The activation set is workspace-prefixed, so even though
        # ``agents:available`` is a global set of user ids, the
        # intersection can only ever contain this workspace's agents.
        queue_agents = self.redis.smembers(self._ws_agents_key(queue_slug))
        filtered = sorted(available & queue_agents)
        if not filtered and available:
            logger.info(
                "get_available_agents: %d agent(s) available but none activated "
                "queue '%s': returning no candidates", len(available), queue_slug,
            )
        return self._reachable(filtered)

    def _reachable(self, agent_ids: List[str]) -> List[str]:
        """Only an agent with a browser open can take a call. Anyone else
        on record as available (their browser closed while the server was
        down, so no disconnect was seen) is taken out of routing on the way:
        each offer to them would cost a caller 25 s (agent_presence). An agent
        being rung for a backup or escalation is passed by until that ring
        is over (call_offers.ringing): an offer would replace it."""
        from app.services.agent_presence import demote_browserless
        from app.services.agent_sockets import has_browser
        from app.services.call_offers import ringing
        live = []
        for agent_id in agent_ids:
            if not has_browser(agent_id):
                demote_browserless(agent_id, qs=self)
            elif not ringing(agent_id):
                live.append(agent_id)
        return live

    def select_agent(self, queue_slug: str, routing_strategy: str,
                     available_agents: List[str], skill_levels: Dict[str, int] = None,
                     call_priority: int = 5,
                     caller_language: Optional[str] = None,
                     agent_languages: Optional[Dict[str, List[str]]] = None,
                     allow_language_fallback: bool = True) -> Optional[str]:
        """Select the next agent based on the queue's routing strategy.

        Language preference runs *before* the strategy: agents whose `languages`
        list includes the caller's language are preferred. If none match, we fall
        back to the full available pool when ``allow_language_fallback`` permits
        (otherwise nobody is selected); translation then starts at conference
        join (caller is responsible for setting `needs_translation` on the Call).

        Args:
            queue_slug: Queue identifier for round-robin state tracking
            routing_strategy: 'fifo', 'round_robin', 'priority', 'skill_based'
            available_agents: Sorted list of available agent ID strings
            skill_levels: Dict mapping agent_id -> skill_level (for skill_based)
            call_priority: 1-10 priority of the incoming call (for priority routing)
            caller_language: BCP-47 code (e.g. 'es-ES') the caller speaks
            agent_languages: Map of agent_id -> list of BCP-47 codes they speak

        Returns:
            Selected agent ID string, or None if no agents available
        """
        if not available_agents:
            return None

        # Language-preference pass: narrow to agents who speak the caller's language
        candidate_pool = available_agents
        if caller_language and agent_languages:
            matching = [
                a for a in available_agents
                if caller_language in (agent_languages.get(a) or [])
            ]
            if not matching and not allow_language_fallback:
                # The queue's policy says hold out for a real speaker rather
                # than settle for translation right now. Returning nobody
                # leaves the caller in the queue, where the hold cycle and the
                # existing hold cap still apply, so "wait" never means
                # "wait forever", it means "wait until the cap turns this into
                # a callback".
                logger.info(
                    f"No agents speak {caller_language} in queue "
                    f"'{queue_slug}' and the policy declines to fall back: "
                    "leaving the caller queued"
                )
                return None
            if matching:
                candidate_pool = matching
                logger.info(
                    f"Language match: {len(matching)}/{len(available_agents)} agents speak "
                    f"{caller_language} for queue '{queue_slug}'"
                )
            else:
                logger.info(
                    f"No agents speak {caller_language} in queue '{queue_slug}': "
                    f"falling back to all available, translation will be needed"
                )

        if routing_strategy == 'fifo':
            return self._strategy_fifo(candidate_pool)
        elif routing_strategy == 'round_robin':
            return self._strategy_round_robin(queue_slug, candidate_pool)
        elif routing_strategy == 'priority':
            return self._strategy_priority(candidate_pool, skill_levels or {}, call_priority)
        elif routing_strategy == 'skill_based':
            return self._strategy_skill_based(candidate_pool, skill_levels or {})
        else:
            return self._strategy_round_robin(queue_slug, candidate_pool)

    def _strategy_fifo(self, available_agents: List[str]) -> str:
        """FIFO: pick the agent who has been idle longest (oldest last_assigned timestamp)."""
        oldest_time = None
        oldest_agent = available_agents[0]

        for agent_id in available_agents:
            last_assigned = self.redis.get(f"agent_last_assigned:{agent_id}")
            if last_assigned is None:
                return agent_id  # Never assigned = longest idle
            ts = float(last_assigned)
            if oldest_time is None or ts < oldest_time:
                oldest_time = ts
                oldest_agent = agent_id

        return oldest_agent

    def _strategy_round_robin(self, queue_slug: str, available_agents: List[str]) -> str:
        """Round-robin: the next agent, in id order, after the one who was
        given the last call.

        The cursor is that agent, not a position in the list. The list is
        only the agents free right now, so a position would mean a different
        agent each time one goes busy: with A, B and C free, A takes a call,
        the list becomes [B, C], and position 1 gives the next call to C.
        """
        def order(agent_id):
            text = str(agent_id)
            return (0, int(text), '') if text.isdigit() else (1, 0, text)

        rr_key = self._ws_rr_key(queue_slug)
        last = self.redis.get(rr_key)
        if isinstance(last, bytes):
            last = last.decode()
        ring = sorted(available_agents, key=order)
        chosen = ring[0]
        if last not in (None, ''):
            chosen = next((a for a in ring if order(a) > order(last)), ring[0])
        self.redis.set(rr_key, str(chosen))
        return chosen

    def _strategy_priority(self, available_agents: List[str],
                           skill_levels: Dict[str, int], call_priority: int) -> str:
        """Priority-based: high-priority calls get the most skilled agent,
        low-priority calls get the least skilled (preserve experts for urgent work)."""
        agents_with_skill = [
            (agent_id, skill_levels.get(agent_id, 5))
            for agent_id in available_agents
        ]

        if call_priority <= 3:  # High priority
            agents_with_skill.sort(key=lambda x: x[1], reverse=True)
        else:
            agents_with_skill.sort(key=lambda x: x[1])

        return agents_with_skill[0][0]

    def _strategy_skill_based(self, available_agents: List[str],
                              skill_levels: Dict[str, int]) -> str:
        """Skill-based: always pick the agent with the highest skill level."""
        best_agent = available_agents[0]
        best_skill = skill_levels.get(best_agent, 0)

        for agent_id in available_agents[1:]:
            skill = skill_levels.get(agent_id, 0)
            if skill > best_skill:
                best_skill = skill
                best_agent = agent_id

        return best_agent

    def get_skill_levels_for_queue(self, queue_slug: str, agent_ids: List[str]) -> Dict[str, int]:
        """Get skill levels for agents in a specific queue from database."""
        from app.models.queue import QueueAgentAssignment, Queue
        from app.tenancy import DEFAULT_WORKSPACE_ID
        # Slugs repeat across workspaces and webhook callers have no
        # request scope: pin to this service's workspace.
        queue = Queue.query.filter_by(
            slug=queue_slug,
            workspace_id=self.workspace_id or DEFAULT_WORKSPACE_ID,
        ).first()
        if not queue:
            return {}

        numeric_ids = [int(a) for a in agent_ids if a.isdigit()]
        if not numeric_ids:
            return {}

        assignments = QueueAgentAssignment.query.filter(
            QueueAgentAssignment.queue_id == queue.id,
            QueueAgentAssignment.user_id.in_(numeric_ids)
        ).all()

        return {str(a.user_id): a.skill_level for a in assignments}

    def get_languages_for_agents(self, agent_ids: List[str]) -> Dict[str, List[str]]:
        """Look up the BCP-47 languages each agent speaks, from User.languages."""
        from app.models import User

        numeric_ids = [int(a) for a in agent_ids if a.isdigit()]
        if not numeric_ids:
            return {}

        # The ids come from a workspace's own activation sets, so this reads
        # past the request's workspace filter: a workspace-bound agent's
        # request would drop the platform users on a default-workspace queue
        # and read them as English-only.
        users = (User.query.execution_options(workspace_bypass=True)
                 .filter(User.id.in_(numeric_ids)).all())
        return {str(u.id): (u.languages or ['en-US']) for u in users}

    def get_busy_agents(self, queue_slug: str) -> List[str]:
        """Busy agents who activated this queue, as sorted ID strings.

        Counted the way ``get_available_agents`` counts: ``agents:busy`` is a
        global set of user ids, and intersecting it with the queue's
        workspace-prefixed activation set keeps the result to this workspace's
        agents on this queue. The raw global set would report every tenant's
        busy agents on every queue's status and wallboard row.
        """
        busy = self.redis.smembers("agents:busy")
        queue_agents = self.redis.smembers(self._ws_agents_key(queue_slug))
        return sorted(busy & queue_agents)

    def get_agents_by_status(self, status: str) -> List[str]:
        """Get all agents with a specific status"""
        status_key = f"agents:{status}"
        return list(self.redis.smembers(status_key))

    def _get_queue_position(self, queue_id: str, call_id: str) -> int:
        """Get position of call in queue"""
        queue_key = self._ws_queue_key(queue_id)
        calls = self.redis.zrange(queue_key, 0, -1)

        for i, call_str in enumerate(calls):
            call_data = json.loads(call_str)
            if call_data["call_id"] == call_id:
                return i + 1

        return 0

    def _estimate_wait_time(self, queue_id: str, position: int) -> int:
        """Estimate wait time based on queue position and historical data"""
        # Simple estimation: 3 minutes per position
        # In production, use historical average handle time
        avg_handle_time = 180  # 3 minutes average

        return position * avg_handle_time

    # Every entry for one call (KEYS[1] the queue, ARGV[1] the call id), in one
    # step. Read in Python and then removed member by member, an entry
    # rewritten in between (a re-enqueue) would survive the removal. A member that
    # isn't JSON is skipped. The replace variant then adds the call's new
    # entry (ARGV[2] score, ARGV[3] member).
    _REMOVE_CALL_LUA = """
local removed = 0
for _, entry in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do
  local ok, data = pcall(cjson.decode, entry)
  if ok and type(data) == 'table' and data['call_id'] == ARGV[1] then
    removed = removed + redis.call('ZREM', KEYS[1], entry)
  end
end
return removed
"""
    _REPLACE_CALL_LUA = _REMOVE_CALL_LUA.replace(
        'return removed', "redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])\nreturn removed")

    def _requeue_keeps_place(self, queue_id: str) -> bool:
        try:
            from app.models.queue import Queue
            query = Queue.query.filter_by(slug=queue_id)
            if self.workspace_id is not None:
                query = query.filter_by(workspace_id=self.workspace_id)
            row = query.first()
            return True if row is None else bool(row.requeue_keeps_place)
        except Exception:
            return True

    def _remove_call_from_set(self, queue_key: str, call_id: str) -> int:
        """Remove all entries for a call_id from a specific queue sorted set."""
        return int(self.redis.eval(self._REMOVE_CALL_LUA, 1, queue_key, call_id) or 0)

    def remove_call_from_all_queues(self, call_id: str) -> int:
        """Remove a call from all queues. Called when a call ends (hangup, timeout, etc.).

        Scans every workspace's queue keys (``ws:*:queue:*``):
        call sids are globally unique, so this can only ever remove this
        call's own entries, and end-of-call cleanup paths (webhooks,
        watchdog) shouldn't strand a zset entry just because the row was
        re-parented between enqueue and hangup.
        """
        removed = 0
        # Scan all queue keys across workspaces
        for key in self.redis.scan_iter(f"ws:*:{self.queue_prefix}*"):
            removed += self._remove_call_from_set(key, call_id)
        # Also clean up the call data key
        self.redis.delete(f"{self.call_prefix}{call_id}")
        if removed:
            logger.info(f"Removed call {call_id} from {removed} queue entries")
        return removed

    def get_agent_metrics(self, agent_id: str, period_hours: int = 24) -> Dict[str, Any]:
        """Get performance metrics for an agent over a window.

        Handling segments are authoritative for new interactions. Calls that
        predate the timeline migration retain a non-overlapping legacy
        fallback, so the dashboard stays useful during rollout.
        """
        from app.services.interaction_timeline import get_agent_performance

        since = datetime.utcnow() - timedelta(hours=period_hours)
        try:
            agent_id_int = int(agent_id)
        except (TypeError, ValueError):
            agent_id_int = None

        performance = get_agent_performance(since, self.workspace_id)
        row = performance.get(agent_id_int, {}) if agent_id_int is not None else {}

        return {
            "agent_id": agent_id,
            "period_hours": period_hours,
            "calls_handled": row.get('calls_handled', 0),
            "average_handle_time": row.get('average_handle_time', 0.0),
            "current_status": self.get_agent_status(agent_id),
        }

    def get_queue_metrics(self, queue_id: str) -> Dict[str, Any]:
        """Get performance metrics for a queue"""
        status = self.get_queue_status(queue_id)

        # Honor the queue's configured SLA threshold (Settings > Queues).
        # Ad-hoc slugs without a Queue row fall back to the 60s default.
        sla_threshold = 60
        abandon_after = 10
        try:
            from app.models.queue import Queue
            queue_row = Queue.find_by_slug(queue_id)
            if queue_row and queue_row.sla_threshold_seconds:
                sla_threshold = queue_row.sla_threshold_seconds
            if queue_row:
                abandon_after = queue_row.sla_abandon_after_seconds
        except Exception:
            pass

        return {
            **status,
            "available_agents": len(self.get_available_agents(queue_id)),
            "busy_agents": len(self.get_busy_agents(queue_id)),
            "service_level": self._calculate_service_level(
                queue_id, threshold_seconds=sla_threshold,
                abandon_after_seconds=abandon_after,
            ),
            "sla_threshold_seconds": sla_threshold,
        }

    def _calculate_service_level(
        self,
        queue_id: str,
        threshold_seconds: int = 60,
        window_hours: int = 24,
        abandon_after_seconds: Optional[int] = None,
    ) -> Optional[float]:
        """Percentage of queue calls answered within ``threshold_seconds``.

        Computed over the past ``window_hours``. Returns ``None`` when
        there's no data in the window; callers should treat that as
        "not enough data" rather than coerce to 0.
        """
        since = datetime.utcnow() - timedelta(hours=window_hours)
        from app.services.interaction_timeline import calculate_service_level
        return calculate_service_level(
            queue_id,
            since,
            threshold_seconds,
            workspace_id=self.workspace_id,
            abandon_after_seconds=abandon_after_seconds,
        )
