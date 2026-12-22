"""
Queue Management API Endpoints
Handles call queuing, agent assignment, and queue monitoring
"""

from flask import Blueprint, jsonify, request, current_app
from app.services.queue_service import QueueService
from app.utils.errors import safe_error
from app.utils.signalwire_signature import require_signalwire_signature
from app.services.redis_service import get_redis_client
from app.services.callcenter_socketio import emit_call_update
from app.utils.decorators import require_auth, require_role
from app.utils.demo_config import block_in_demo_mode, is_demo_mode
from app.utils.request_logging import payload_keys, request_summary
from app.utils.url_utils import get_base_url, signed_webhook_url
from app.utils.webhook_auth import require_webhook_auth
from app import db
from app.models import Call, User, Conference, ConferenceParticipant, CallLeg, Contact
from app.models.queue import Queue, QueueAgentAssignment
from app.models.user import SUPERVISORY_ROLES
from datetime import datetime, timedelta
import logging
import json
import os
import base64

logger = logging.getLogger(__name__)

queues_bp = Blueprint('queues', __name__)

def get_queue_service(workspace_id=None):
    """Build a queue service bound to a workspace.

    Queue state keys are ``ws:{id}:``-prefixed, so there is no module-level
    singleton. Construction is two attribute assignments, cheap enough per
    call. Pass the owning row's
    workspace (``call.workspace_id`` / ``queue.workspace_id``); ``None``
    resolves to the default workspace (= the deployment in clone-and-own).
    """
    return QueueService(get_redis_client(), workspace_id=workspace_id)


def _lock_for_context(call):
    """Lock the call's row and read it again, before reading its AI context
    to write it back whole. Post-prompt writes the same column under the
    same lock while the caller is on the way here; without it, whichever of
    the two read first wrote the other's change away. A new, unsaved call
    has no row to lock and nobody else writing it."""
    if getattr(call, 'id', None) is None:
        return
    (db.session.query(Call).filter_by(id=call.id)
     .with_for_update().populate_existing().first())


@queues_bp.route('/<queue_id>/route', methods=['POST'])
@require_webhook_auth
def route_call_to_queue(queue_id):
    """
    Route an incoming call to a queue
    Called by AI agents via SWML transfer
    Returns SWML to place caller on hold while waiting for agent

    Auth: HTTP Basic. SignalWire calls this URL after the AI agent's
    transfer SWML; the agent embeds WEBHOOK_AUTH_USER:WEBHOOK_AUTH_PASSWORD
    in the URL it returns. See app.utils.webhook_auth.
    """
    # The URL must carry the token of the call being queued. Its signature
    # alone covers the path, and the agent routes that hand these URLs out
    # are public, so without this anyone could queue a made-up caller.
    # Checked before anything else runs, the failure cleanup included: the
    # leg in the body must be the call the token was minted for. A leg we
    # have no row for is refused too; calls are created by the inbound
    # routes, never here.
    from app.utils.webhook_auth import callback_names_call
    _body = request.get_json(silent=True) or {}
    _leg = ((_body.get('call') or {}).get('call_id')
            or _body.get('CallSid') or _body.get('call_id'))
    _named = Call.query.filter_by(signalwire_call_sid=_leg).first() if _leg else None
    if _named is None or not callback_names_call(_named.id):
        logger.warning("/route refused: no valid token for the call on the URL")
        return jsonify({'error': 'invalid call token'}), 403
    try:
        logger.info(f"Queue route hit: /api/queues/{queue_id}/route")
        data = request.json or {}
        logger.info("Queue route request: %s", request_summary(request, data))

        # Extract call information from SignalWire webhook
        # SignalWire sends call info nested under 'call' key
        call_data = data.get('call', {})
        call_id = call_data.get('call_id') or data.get('CallSid') or data.get('call_id')
        caller_number = call_data.get('from_number') or data.get('From') or data.get('caller_number')

        # PRIORITY 1: Check for base64-encoded context in URL query param (most reliable)
        # AI agents encode context as ?ctx=<base64> in the transfer URL
        ctx_param = request.args.get('ctx')
        url_context = {}
        if ctx_param:
            try:
                ctx_json = base64.urlsafe_b64decode(ctx_param.encode()).decode()
                url_context = json.loads(ctx_json)
                logger.debug(
                    "Decoded URL context fields: %s",
                    payload_keys(url_context),
                )
            except Exception as e:
                # Malformed context is a wiring bug, so log it as an error,
                # then fail open to no context (a live call must still route).
                logger.error(
                    "REJECTED malformed ctx param on /route (proceeding "
                    "without it): %s", e,
                )

        # PRIORITY 2: Get context from request body global_data (backup)
        # The AI agents also set global_data which SignalWire may or may not forward
        global_data = data.get('global_data', {})

        # Merge: URL context takes priority over body global_data
        # This ensures we get the data even if SignalWire doesn't forward global_data
        merged_global_data = {**global_data, **url_context}
        global_data = merged_global_data

        # Keys only: this blob routinely carries caller names and
        # interaction history.
        logger.info("Merged context fields: %s", payload_keys(global_data))
        logger.debug(f"caller_number: {caller_number}, call_id: {call_id}")

        context = {
            # Top-level request fields, falling back to global_data
            'customer_name': data.get('customer_name') or global_data.get('customer_name'),
            'account_number': data.get('account_number') or global_data.get('account_number'),
            'issue_description': data.get('issue_description') or global_data.get('issue') or global_data.get('reason'),
            'ai_summary': data.get('ai_summary') or global_data.get('ai_summary'),
            # Fields from AI agents
            'reason': global_data.get('reason'),
            'issue': global_data.get('issue'),
            'urgency': global_data.get('urgency'),
            'urgency_reason': global_data.get('urgency_reason'),
            'department': global_data.get('department'),
            'interest': global_data.get('interest'),
            'company': global_data.get('company'),
            'budget': global_data.get('budget'),
            'error_message': global_data.get('error_message'),
            'source_agent': global_data.get('source_agent'),
            'caller_language': global_data.get('caller_language'),
            # Keep full global_data as fallback
            'global_data': global_data
        }

        # Caller's preferred language (BCP-47, e.g. 'es-ES'). Used by select_agent
        # to prefer language-matched agents and decide whether translation is needed.
        caller_language = global_data.get('caller_language') or 'en-US'

        # Clean up None values
        context = {k: v for k, v in context.items() if v is not None}

        # If no meaningful context was provided (direct inbound, no AI triage),
        # mark it so the agent dashboard shows something useful
        if not context or context == {'global_data': {}} or context.get('global_data') == {}:
            context['source'] = context.get('source', 'direct_inbound')

        # Create or update the call record. In hosted mode the row normally
        # exists already (created and attributed to a workspace at
        # /initial-call before the AI transferred here); the new-row path
        # below is the clone-and-own case plus a verify-first backstop.
        call = Call.query.filter_by(signalwire_call_sid=call_id).first() if call_id else None
        # Never enqueue a call the backend already knows is over. A terminal
        # row here means this /route hit is stale: a replayed transfer, a
        # webhook that raced past the teardown, or an AI session
        # acting after its call died. Enqueueing it parks a dead call in the
        # queue: dashboards show a phantom waiting caller, the announcement
        # loop TTSes into nothing, and the hold timeout eventually mints a
        # callback promise nobody heard. Refuse with a plain hangup instead.
        if call is not None and (
            call.status in Call.TERMINAL_STATUSES or call.ended_at is not None
        ):
            logger.warning(
                f"/route refused for call {call_id} (db id {call.id}): call is "
                f"already terminal (status={call.status!r}, "
                f"end_reason={call.end_reason!r}): returning hangup SWML "
                f"instead of enqueueing into '{queue_id}'"
            )
            return jsonify({
                "version": "1.0.0",
                "sections": {"main": ["hangup"]},
            })

        created_call_here = call is None
        if not call:
            route_ws_binding = None
            owner_user_id = None
            route_ws_id = None
            if is_demo_mode():
                # Verify-first backstop: a new row here means the
                # call skipped /initial-call somehow, so apply the same gate.
                from app.hosted import hooks
                route_ws_binding = hooks.workspace_for_number(caller_number)
                if route_ws_binding is None:
                    logger.info(
                        "/route: rejecting unattributed call %s from "
                        "unverified number", call_id,
                    )
                    hooks.note_rejected_inbound(caller_number, 'route')
                    return jsonify(hooks.unverified_reject_swml())
                route_ws_id, owner_user_id = route_ws_binding
            else:
                from app.models.user import inbound_call_owner
                owner_user_id = inbound_call_owner().id

            call = Call(
                signalwire_call_sid=call_id,
                user_id=owner_user_id,
                workspace_id=route_ws_id,  # None: the flush stamper picks the default
                from_number=caller_number,
                destination=call_data.get('to_number') or data.get('To'),
                # A caller reaching the queue: the column's default is
                # 'outbound', which would make our own number their
                # customer_number.
                direction='inbound',
                status='waiting',
                destination_type='phone',
                handler_type='human',
                created_at=datetime.utcnow(),
                queue_id=queue_id
            )
            db.session.add(call)

        # Store the AI context (customer info the AI agent collected).
        # Merge, don't replace: /route and /api/webhooks/post-prompt run
        # concurrently by design. The AI transfer that redirects the caller
        # here also fires the post-prompt, which writes parsed_summary /
        # session_summaries onto this same column, and a full overwrite
        # would drop whichever landed first.
        if context:
            _lock_for_context(call)
            merged_ai_context = {**(call.ai_context_dict or {}), **context}
            call.ai_context = json.dumps(merged_ai_context)

        # Persist the caller's language for the agent UI and auto-start
        # hooks, but only when the AI reported one. The 'en-US' routing
        # default is a guess: stamped here it would block the post-prompt
        # seeder (which fills empty columns only) and put a made-up en-US
        # into Contact.preferred_language for callers whose language the
        # tool never captured.
        from app.services.call_language import normalize_language
        learned_language = normalize_language(global_data.get('caller_language'))
        if learned_language:
            call.caller_language = learned_language

        # Ensure call is marked as 'waiting' in queue
        if call.status not in ['waiting', 'assigned', 'active', 'ended']:
            call.status = 'waiting'
        call.queue_id = queue_id

        # Update the Contact with AI-collected information, scoped to the
        # call's workspace in hosted mode (phone is unique per workspace;
        # the unscoped helper could bind another tenant's contact).
        contact_id = None
        # A call we placed (agent or AI outbound, a callback): the customer is
        # the destination; from_number is our own number.
        # A call already on record knows its caller, and the request's
        # "from" is not always them: a hosted test caller is dialled by us,
        # so "from" is our own number. Reading it from the request would move
        # the call to a new contact under our number when it reached a
        # queue, and the caller's own page would show no call in its history.
        customer_number = (
            call.customer_number
            if call is not None and (call.direction == 'outbound'
                                     or (not created_call_here and call.customer_number))
            else caller_number)
        if customer_number:
            try:
                # Both branches go through contact_directory: one canonical
                # key, and a create that survives losing the race to another
                # writer for the same number. The demo branch pins the
                # workspace explicitly; clone-and-own passes None and lets the
                # flush stamper decide.
                from app.services.contact_directory import resolve_contact
                contact = resolve_contact(
                    call.workspace_id if (is_demo_mode() and call.workspace_id) else None,
                    customer_number,
                    display_name=customer_number,
                    account_tier='free',
                    account_status='prospect',
                )
                if contact is None:
                    raise ValueError(f'unusable caller number {customer_number!r}')
                db.session.flush()
                contact_id = contact.id

                # Shared no-clobber projection of AI-learned fields, with
                # the same rules as the post-prompt writer, so mid-call
                # transfer and call-end enrichment can't drift apart.
                from app.services.contact_enrichment import (
                    apply_learned_contact_fields,
                )
                extra_fields = {
                    field: context[field]
                    for field in ('department', 'interest', 'budget', 'urgency')
                    if context.get(field)
                }
                contact_updated = apply_learned_contact_fields(
                    contact,
                    {
                        'customer_name': context.get('customer_name'),
                        'company': context.get('company'),
                        'caller_language': context.get('caller_language'),
                    },
                    custom_extras=extra_fields,
                )

                # Update last interaction timestamp
                contact.last_interaction_at = datetime.utcnow()
                contact_updated = True
                # Count the call once, where its row is created. Calls
                # arriving from initial-call were already counted there; the
                # terminal call-status webhook reconciles from truth via
                # Contact.update_stats().
                if created_call_here:
                    # SQL-side increment: this writer takes no lock on the
                    # contact row (deliberately, see below), so a Python
                    # read-modify-write could lose a concurrent bump.
                    contact.total_calls = Contact.total_calls + 1
                # Locking: unlike the post-prompt writer, this path never locks
                # the Contact, and locks the Call only for the ai_context
                # merges (_lock_for_context, held to the next commit). The
                # transaction runs a socket emit and, further down, Redis
                # dispatch, so wider row locks would be held across network
                # I/O. The racy writes are made safe individually instead:
                # ai_context merges under the call lock, and total_calls
                # increments in SQL.

                # Link call to contact (a call we placed keeps the contact we
                # called)
                if call and not (call.direction == 'outbound' and call.contact_id):
                    call.contact_id = contact.id

                if contact_updated:
                    logger.info(f"Updated contact {contact.id} ({contact.phone}) with AI-collected data")
                    # Emit contact update to the contact's workspace
                    from app import socketio
                    from app.services.ws_rooms import workspace_room
                    socketio.emit('contact_update', {
                        'contact': contact.to_dict_minimal()
                    }, room=workspace_room(contact.workspace_id))
                    logger.info(f"Emitted contact_update for contact {contact.id}")

            except Exception as e:
                logger.error(f"Error updating contact with AI data: {str(e)}")
                # Don't fail the queue routing if contact update fails

        # The AI has handed the caller to a person's queue: its part of the
        # call is over. End its leg, or the call's legs show the AI still on
        # it through the whole human conversation.
        if call.id:
            for leg in CallLeg.query.filter_by(call_id=call.id, leg_type='ai_agent', ended_at=None):
                leg.end_leg(reason='handed_to_queue')

        db.session.commit()

        # Compute strategy params for the unified helper. /route gets richer
        # data than /direct-inbound (skill levels for skill_based/priority
        # routing, language-matched dispatch), so pass them through.
        # Webhook context: no g.workspace_id, so pin both the queue-config
        # lookup and the Redis keys to the call's workspace (slugs repeat
        # across workspaces).
        from app.tenancy import DEFAULT_WORKSPACE_ID
        call_ws_id = (call.workspace_id if call else None) or DEFAULT_WORKSPACE_ID
        service = get_queue_service(workspace_id=call_ws_id)
        available_agents = service.get_available_agents(queue_id)
        queue_config = Queue.query.filter_by(
            slug=queue_id, workspace_id=call_ws_id
        ).first()
        routing_strategy = queue_config.routing_strategy if queue_config else 'round_robin'

        # Their place in line: the queue's default, moved by the AI's read of
        # the urgency and by VIP (services/call_priority). A priority in the
        # AI's data is ignored; the backend decides.
        from app.services.call_priority import call_priority
        vip_contact = db.session.get(Contact, call.contact_id) if call and call.contact_id else None
        priority = call_priority(queue_config, context.get('urgency'), vip_contact)
        context['priority'] = priority
        # Kept with the call: a declined offer or a return re-enqueues from it.
        _lock_for_context(call)
        call.ai_context = json.dumps({**(call.ai_context_dict or {}), 'priority': priority})
        db.session.commit()

        skill_levels = {}
        if routing_strategy in ('skill_based', 'priority') and available_agents:
            skill_levels = service.get_skill_levels_for_queue(queue_id, available_agents)

        agent_languages = {}
        if available_agents:
            agent_languages = service.get_languages_for_agents(available_agents)

        # Queue onboarding, the same helper /direct-inbound uses. From here
        # both ingress paths (PSTN direct and AI-agent transfer) follow the
        # same lifecycle: enqueue in Redis, emit queue_update, immediate-
        # dispatch if an agent is available, start announcement loop otherwise,
        # return SWML, all behind call_transport.build_ingress_swml.
        from app.services.call_transport import build_ingress_swml
        base_url = get_base_url()
        swml_response = build_ingress_swml(
            call=call,
            queue_slug=queue_id,
            context=context,
            base_url=base_url,
            routing_strategy=routing_strategy,
            caller_language=caller_language,
            agent_languages=agent_languages,
            skill_levels=skill_levels,
            priority=priority,
            # AI agents transfer here mid-conversation. live_transcribe may
            # already be running on the caller leg from the agent's SWML;
            # starting it again is a no-op on SignalWire's side and keeps
            # post-transfer transcripts flowing to our webhook when nothing
            # started it yet.
            start_live_transcribe=True,
        )
        logger.info(f"/route call {call_id} → transport={call.transport} (conference name: interaction-{call_id})")
        return jsonify(swml_response)


    except Exception as e:
        logger.error(f"Error routing call to queue {queue_id}: {str(e)}")
        # The exception may have happened after enqueue_call emitted
        # queue_update 'added' to the frontend. SignalWire is about to hang up
        # the caller (per our 500-response SWML below) but no call_status webhook
        # may fire to drive the normal cleanup. Without these emits, the call
        # sits forever in the frontend's queuedCalls list as a ghost banner.
        try:
            call_to_end = Call.find_by_sid(call_id) if call_id else None
            if call_to_end:
                call_to_end.update_status('failed')
                call_to_end.ended_at = call_to_end.ended_at or datetime.utcnow()
                db.session.commit()
                # 'failed' is terminal (Call.TERMINAL_STATUSES) and the
                # watchdog never revisits a terminal row, so this is the last
                # chance to reconcile the caller's memory for a route that
                # blew up mid-transfer.
                from app.services.contact_enrichment import finalize_call_memory
                finalize_call_memory(call_to_end)
                from app import socketio
                from app.services.ws_rooms import workspace_room
                fail_room = workspace_room(call_to_end.workspace_id)
                socketio.emit('call_ended', {
                    'callId': call_to_end.id,
                    'call_sid': call_to_end.signalwire_call_sid,
                    'reset_ui': True,
                }, room=fail_room)
                socketio.emit('queue_update', {
                    'call': call_to_end.to_dict(include_contact=True),
                    'queue_id': queue_id,
                    'action': 'ended',
                }, room=fail_room)
                try:
                    if get_redis_client():
                        get_queue_service().remove_call_from_all_queues(call_id)
                except Exception as cleanup_err:
                    logger.warning(f"Redis queue cleanup failed: {cleanup_err}")
                logger.info(f"Emitted cleanup events for failed-route call {call_id}")
        except Exception as cleanup_err:
            logger.error(f"Cleanup after /route failure also failed: {cleanup_err}")
        return jsonify({
            "version": "1.0.0",
            "sections": {
                "main": [{
                    "play": {
                        "url": "say:We're experiencing technical difficulties. Please try again later."
                    }
                }, {
                    "hangup": {}
                }]
            }
        }), 500


@queues_bp.route('/<queue_slug>/direct-inbound', methods=['POST'])
@require_signalwire_signature
# SignalWire's own signature is checked (when SIGNALWIRE_SIGNING_KEY is set);
# our webhook auth is not.
# No @require_webhook_auth, deliberately, until the URL producers sign it.
# This is a phone-number target: the URL SignalWire stores for a
# `human_direct` number is built unsigned (api/admin.py
# _compute_phone_routing_url returns a bare f-string; services/fabric_sync.py
# re-hosts primary_request_url verbatim; both sign only the status callback).
# WEBHOOK_AUTH_REQUIRED defaults to 'true' (docker-compose.yml, prod too), so
# decorating this route would return 401 with no SWML for every inbound PSTN
# call to such a number: dead air on any install that keeps the default.
# The sibling phone targets /api/swml/initial-call and /api/swml/ai-specialist
# are undecorated for the same reason. To authenticate this route properly:
# route the human_direct result through signed_webhook_url(..., persistent=True)
# at both producers and re-push with fabric_sync so stored URLs carry the token.
# The unauthenticated route's actual harm (a forged call inflating
# returning-caller signals) is handled instead by counting only terminal
# calls in _caller_memory.
def direct_inbound_queue(queue_slug):
    """Direct inbound call entry point: bypasses the AI and routes straight
    to a human queue.

    Caller-in-conference flow:
    - Caller is placed in ``interaction-<call_sid>`` conference immediately
    - If an agent is available at call arrival, they're notified now; their
      WebRTC leg joins the same conference on Accept
    - If no agent is available, caller stays in the conference with hold
      media. When an agent later flips to 'available', queue_service's
      push-dispatch hook fires the same notification path, with no /route
      polling.

    Waiting-caller audio (position announcements, the hold-cap callback
    promise) is spoken by the SWML hold cycle
    (``queue_dispatch.hold_cycle_swml``). A DTMF menu on hold (callback, AI
    specialist, keep holding) would go in those cycle documents as an SWML
    ``prompt``.
    """
    try:
        logger.info(f"Direct inbound call → queue '{queue_slug}'")
        data = request.json or {}
        call_data = data.get('call', {})
        call_id = call_data.get('call_id') or data.get('CallSid')
        caller_number = call_data.get('from_number') or data.get('From')
        to_number = call_data.get('to_number') or data.get('To')

        logger.info(f"Direct inbound: call_id={call_id}, from={caller_number}, to={to_number}")

        # Hosted demo: per-caller-ID inbound ratelimit, the same cheap
        # Redis check /initial-call runs.
        from app.hosted import hooks
        _reject = hooks.inbound_ratelimit_reject(caller_number)
        if _reject is not None:
            logger.info(
                "Direct inbound from %s rejected by hosted ratelimit", caller_number,
            )
            return jsonify(_reject)

        # Create / hydrate Call record so webhooks + dashboard can track it
        call = Call.query.filter_by(signalwire_call_sid=call_id).first() if call_id else None

        # Verify-first gate (hosted mode only): new inbound calls are
        # accepted only from numbers bound to a live workspace. Anything
        # else gets reject SWML and no Call/Contact rows.
        ws_binding = None
        if is_demo_mode():
            ws_binding = hooks.workspace_for_number(caller_number)
            if call is None and ws_binding is None:
                logger.info(
                    "direct_inbound: rejecting inbound from unverified number "
                    "(call %s)", call_id,
                )
                hooks.note_rejected_inbound(caller_number, 'direct-inbound')
                return jsonify(hooks.unverified_reject_swml())

        # Resolve the queue inside the attributed workspace: slugs repeat
        # across workspaces and this webhook runs unscoped. Clone-and-own
        # (no binding) pins to the default workspace, which holds all rows.
        from app.tenancy import DEFAULT_WORKSPACE_ID
        queue_ws_id = (
            ws_binding[0] if ws_binding is not None
            else (call.workspace_id if call is not None else None)
        ) or DEFAULT_WORKSPACE_ID
        queue = Queue.query.filter_by(
            slug=queue_slug, workspace_id=queue_ws_id
        ).first()
        if not queue:
            logger.warning(f"Direct inbound: unknown queue '{queue_slug}'")
            return jsonify({
                "version": "1.0.0",
                "sections": {
                    "main": [
                        {"play": {"url": "say:We're sorry, this number is not configured correctly. Please try again later."}},
                        "hangup"
                    ]
                }
            })

        # Caller's conference, the same name push-dispatch uses when an agent
        # later flips to available. Deterministic from call_sid so any code
        # path can derive it without DB lookup.
        conference_name = f"interaction-{call_id}"

        created_call_here = call is None
        if not call:
            ws_id = None
            if ws_binding is not None:
                # Verified inbound: call + contact belong to the bound
                # workspace, attributed to the visitor who paired the number.
                ws_id, owner_user_id = ws_binding
                logger.info(
                    "direct_inbound: attributed call %s to workspace %s (user %s)",
                    call_id, ws_id, owner_user_id,
                )
            else:
                # Clone-and-own only; hosted inbound was gated above.
                from app.models.user import inbound_call_owner
                owner_user_id = inbound_call_owner().id

            call = Call(
                signalwire_call_sid=call_id,
                user_id=owner_user_id,
                workspace_id=ws_id,  # None: the flush stamper derives or defaults it
                from_number=caller_number,
                destination=to_number or 'unknown',
                destination_type='phone',
                direction='inbound',
                handler_type='human',
                # 'waiting', not 'pending': no call-state webhook comes
                # for an inbound SWML leg (see call_watchdog), so
                # nothing would promote a 'pending' row and the call
                # would never show in the queue UI. A carrier retry
                # storm (one failed dial can send several webhooks in
                # seconds) can still create phantom rows here; the
                # watchdog reaps them once they go stale.
                status='waiting',
                queue_id=queue_slug,
                ai_context=json.dumps({'source': 'direct_inbound', 'queue': queue_slug}),
                transcription_active=True,
                conference_name=conference_name,
                created_at=datetime.utcnow()
            )
            db.session.add(call)
        else:
            call.conference_name = conference_name

        # Contact lookup or create, scoped to the attributed workspace in
        # hosted mode (phone is unique per workspace; the unscoped helper
        # could bind another tenant's contact).
        contact_id = None
        if caller_number:
            try:
                # See the matching block in the queue-routing path above:
                # same reasons, same helper. Direct inbound is the likeliest
                # place to actually lose the race: the caller is often the
                # hosted-demo visitor whose own contact was seeded moments
                # earlier by pairing.
                from app.services.contact_directory import resolve_contact
                contact = resolve_contact(
                    ws_binding[0] if ws_binding is not None else None,
                    caller_number,
                    display_name=caller_number,
                    account_tier='free',
                    account_status='prospect',
                )
                if contact is None:
                    raise ValueError(f'unusable caller number {caller_number!r}')
                db.session.flush()
                call.contact_id = contact.id
                contact_id = contact.id
                contact.last_interaction_at = datetime.utcnow()
                # Once per created call: carrier retry storms re-enter this
                # block for the same call row and would inflate the stat.
                # SQL-side increment: unlocked writer, let the DB add.
                if created_call_here:
                    contact.total_calls = Contact.total_calls + 1
            except Exception as e:
                logger.warning(f"Direct inbound: failed to create contact: {e}")

        db.session.commit()

        # Queue onboarding through call_transport.build_ingress_swml: the
        # Conference row, Redis enqueue, the queue_update 'added' emit,
        # immediate dispatch and agent notification, the announcement loop,
        # and the SWML. This route emits nothing itself.
        from app.services.call_transport import build_ingress_swml
        from app.services.call_language import derive_call_language
        # No AI ran to judge urgency: the queue's own default (1 is the most
        # urgent), a VIP one place ahead.
        from app.services.call_priority import call_priority
        vip_contact = db.session.get(Contact, contact_id) if contact_id else None
        priority = call_priority(queue, None, vip_contact)
        # Kept with the call: a declined offer or a return re-enqueues from it
        # (without it the re-enqueue would read 5, whatever the queue's
        # default).
        _lock_for_context(call)
        call.ai_context = json.dumps({**(call.ai_context_dict or {}), 'priority': priority})
        db.session.commit()
        swml_response = build_ingress_swml(
            call=call,
            queue_slug=queue_slug,
            context={
                'source': 'direct_inbound',
                'queue': queue_slug,
                'priority': priority,
                'contact_id': contact_id,
            },
            base_url=get_base_url(),
            routing_strategy=queue.routing_strategy if queue else 'round_robin',
            # No AI triage ran, so the contact's documented language is the
            # best signal we have. It drives agent language-matching and the
            # live_transcribe language for this leg.
            caller_language=derive_call_language(call),
            priority=priority,
            start_live_transcribe=True,
        )

        logger.info(
            f"Direct inbound call {call_id} → transport={call.transport} "
            f"(conference name: {conference_name})"
        )
        return jsonify(swml_response)

    except Exception as e:
        logger.error(f"Error in direct_inbound_queue: {str(e)}")
        return jsonify({
            "version": "1.0.0",
            "sections": {
                "main": [
                    {"play": {"url": "say:We're experiencing technical difficulties. Please try again later."}},
                    "hangup"
                ]
            }
        }), 500


@queues_bp.route('/<queue_slug>/hold', methods=['POST'])
@require_webhook_auth
def hold_cycle(queue_slug):
    """One iteration of the SWML hold cycle for a parked caller.

    This is the ``transfer`` target of the queue entry SWML (and of every
    cycle document it returns), fetched by SignalWire while the caller's leg
    is alive; each fetch is a decision point. All state logic lives in
    ``queue_dispatch.hold_cycle_swml``. This wrapper only resolves request
    params and makes sure SignalWire always receives a playable document:
    a 5xx here would strand a live caller in dead air, the failure the hold
    cycle exists to prevent.

    Auth: ``require_webhook_auth``, which accepts both callback schemes (a
    ``signed_webhook_url`` token or HTTP Basic), as on the other queue
    webhooks.
    """
    from app.services import queue_dispatch

    call_sid = request.args.get('call_sid')
    if not call_sid:
        data = request.json or {}
        call_sid = (data.get('call') or {}).get('call_id') or data.get('call_id')
    try:
        cycle = max(1, int(request.args.get('n', 1)))
    except (TypeError, ValueError):
        cycle = 1

    try:
        swml = queue_dispatch.hold_cycle_swml(
            call_sid, queue_slug, cycle, get_base_url(),
        )
        return jsonify(swml)
    except Exception as e:
        logger.error(
            f"hold_cycle failed for call {call_sid!r} in '{queue_slug}' "
            f"(cycle {cycle}): {e}"
        )
        return jsonify({
            "version": "1.0.0",
            "sections": {"main": [
                {"play": {"url": (
                    "say:We're sorry, we're having trouble connecting you. "
                    "Please try your call again later. Goodbye."
                )}},
                "hangup",
            ]}
        })


@queues_bp.route('/hold-status', methods=['POST'])
@require_webhook_auth
def hold_queue_status():
    """Events from the ``enter_queue`` of a hold segment (its ``status_url``,
    built by ``queue_dispatch.hold_status_url``): ``calling.call.queue`` with
    ``params.status`` enqueue, dequeue or leave.

    A ``leave`` is a hangup or the leg moving on (the segment's wait ran out,
    an Answer moved the caller), so it starts caller_presence's leave check,
    which tells the two apart by whether the leg fetched another document.
    ``t`` in the query is the recorded time of the fetch that served the
    segment. Nothing connects to these queues, so a ``dequeue`` means
    something else is using the queue name.

    Always 200: SignalWire shouldn't retry on our errors.
    """
    from app.services import caller_presence
    from app.tenancy import workspace_context

    data = request.get_json(silent=True) or {}
    params = data.get('params') or {}
    status = params.get('status')
    call_sid = request.args.get('call_sid') or params.get('call_id')
    event_sid = params.get('call_id')
    try:
        if event_sid and call_sid and event_sid != call_sid:
            logger.warning(f"hold-status: event for leg {event_sid!r} on the URL of {call_sid!r}; ignored")
            return jsonify({'ok': True, 'ignored': 'leg_mismatch'}), 200
        if status == 'dequeue':
            logger.warning(f"hold-status: {call_sid} was taken from hold queue {params.get('name')!r} "
                           f"by something connecting to it; the hold cycle never does")
        if status != 'leave' or not call_sid:
            return jsonify({'ok': True, 'status': status}), 200

        def _number(raw):
            try:
                return float(raw) if raw not in (None, '') else None
            except (TypeError, ValueError):
                return None

        segment_seen_at = _number(request.args.get('t'))
        leave_ts = _number(params.get('leave_ts'))
        call = Call.find_by_sid(call_sid)
        if call is None:
            return jsonify({'ok': True, 'ignored': 'unknown_call'}), 200
        with workspace_context(call.workspace_id):
            if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
                return jsonify({'ok': True, 'ignored': 'ended'}), 200
            caller_presence.caller_left_hold(
                call,
                left_at=leave_ts / 1e6 if leave_ts else None,
                segment_seen_at=segment_seen_at,
            )
        return jsonify({'ok': True, 'status': 'leave'}), 200
    except Exception as e:
        logger.error(f"hold-status failed for {call_sid!r}: {e}")
        return jsonify({'ok': False}), 200


@queues_bp.route('/after-conference', methods=['POST'])
@require_webhook_auth
def after_conference():
    """Decision document for a caller leg whose interaction conference just
    ended under it.

    This is the ``transfer`` target that follows every caller-side
    ``join_conference`` (queue entry SWML and the hold cycle's join
    document). The agent's conference member joins with ``end_on_exit``, so
    the agent leaving (return-to-queue, end of call, browser death) ends
    the conference and the caller's leg fetches this. All state logic lives
    in ``queue_dispatch.after_conference_swml``: a returned-to-queue caller
    hears the handoff announcement and re-enters the SWML hold cycle;
    everyone else gets a hangup.

    Same never-5xx rule as /hold: SignalWire must always receive a
    playable document, since a 5xx here strands a live caller in dead air.

    Auth: ``require_webhook_auth``, which accepts both callback schemes (a
    ``signed_webhook_url`` token or HTTP Basic), as on the other queue
    webhooks.
    """
    from app.services import queue_dispatch

    call_sid = request.args.get('call_sid')
    if not call_sid:
        data = request.json or {}
        call_sid = (data.get('call') or {}).get('call_id') or data.get('call_id')

    try:
        swml = queue_dispatch.after_conference_swml(call_sid, get_base_url())
        return jsonify(swml)
    except Exception as e:
        logger.error(f"after_conference failed for call {call_sid!r}: {e}")
        return jsonify({
            "version": "1.0.0",
            "sections": {"main": [
                {"play": {"url": (
                    "say:We're sorry, we're having trouble connecting you. "
                    "Please try your call again later. Goodbye."
                )}},
                "hangup",
            ]}
        })


@queues_bp.route('/join-conference', methods=['POST', 'GET'])
@require_webhook_auth
def join_conference_document():
    """Where an agent's Answer moves the caller (calling.transfer from
    queue_dispatch.bring_caller_to_agent): the join document for the call's
    interaction conference, or back to holding if it isn't anyone's to
    answer. Same never-5xx rule and auth as /after-conference."""
    from app.services import queue_dispatch

    call_sid = request.args.get('call_sid')
    if not call_sid:
        data = request.get_json(silent=True) or {}
        call_sid = (data.get('call') or {}).get('call_id') or data.get('call_id')
    try:
        return jsonify(queue_dispatch.join_document_swml(call_sid, get_base_url()))
    except Exception as e:
        logger.error(f"join_conference_document failed for call {call_sid!r}: {e}")
        return jsonify({
            "version": "1.0.0",
            "sections": {"main": [
                {"play": {"url": (
                    "say:We're sorry, we're having trouble connecting you. "
                    "Please try your call again later. Goodbye."
                )}},
                "hangup",
            ]}
        })


@queues_bp.route('/hold-music', methods=['GET'])
def hold_music():
    """The bundled hold-music segment the hold cycle plays between position
    announcements (``backend/app/assets/hold_music.wav``, regenerate with
    ``backend/scripts/generate_hold_music.py`` and keep
    ``queue_dispatch.HOLD_MUSIC_SECONDS`` matching its length).

    Deliberately unauthenticated: SignalWire's media player fetches this as
    plain audio (no webhook auth is attached to ``play`` URLs), and the
    asset is not sensitive. ``conditional=True`` serves range requests,
    which media fetchers commonly issue.
    """
    import os as _os
    from flask import send_file
    asset = _os.path.join(
        _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
        'assets', 'hold_music.wav',
    )
    try:
        return send_file(asset, mimetype='audio/wav', conditional=True)
    except Exception as e:
        logger.error(f"hold-music asset unavailable: {e}")
        return jsonify({'error': 'hold music asset missing'}), 404


@queues_bp.route('/<queue_id>/status', methods=['GET'])
@require_auth
def get_queue_status(queue_id):
    """
    Get current queue statistics
    """
    try:
        service = get_queue_service(workspace_id=request.current_user.workspace_id)
        status = service.get_queue_status(queue_id)
        metrics = service.get_queue_metrics(queue_id)

        return jsonify({
            **status,
            **metrics
        })

    except Exception as e:
        logger.error(f"Error getting queue status: {str(e)}")
        return jsonify({"error": "Failed to get queue status"}), 500


@queues_bp.route('/wallboard', methods=['GET'])
@require_auth
def get_wallboard():
    """Aggregate wallboard row per active queue.

    One call instead of N per-queue /status fetches: live depth/waits from
    Redis, 24h service level against each queue's own SLA threshold, and
    measured queue attempts, with a non-overlapping fallback for legacy calls.
    """
    try:
        from datetime import timedelta
        from app.services.interaction_timeline import get_queue_volume

        service = get_queue_service(workspace_id=request.current_user.workspace_id)
        since = datetime.utcnow() - timedelta(hours=24)

        rows = []
        for queue in Queue.get_active_queues():
            metrics = service.get_queue_metrics(queue.slug)
            metrics.pop('calls', None)  # wallboard doesn't need per-call previews

            volume = get_queue_volume(
                queue.slug, since, workspace_id=queue.workspace_id,
            )
            offered = volume['offered']
            answered = volume['answered']
            abandoned = volume['abandoned']

            rows.append({
                **metrics,
                'slug': queue.slug,
                'display_name': queue.display_name,
                'offered_24h': offered,
                'answered_24h': answered,
                'abandoned_24h': abandoned,
                'abandon_rate': round(100.0 * abandoned / offered, 1) if offered else None,
            })

        return jsonify({'queues': rows, 'window_hours': 24})

    except Exception as e:
        logger.error(f"Error building wallboard: {str(e)}")
        return jsonify({"error": "Failed to build wallboard"}), 500


@queues_bp.route('/agent/status', methods=['GET'])
@require_auth
def get_agent_status():
    """The signed-in agent's status, as every tab of theirs should show it.
    A page asks on load and whenever its socket (re)connects, since a change
    broadcast while it was away never reached it."""
    from app.services.agent_presence import current_status
    try:
        return jsonify({"status": current_status(request.current_user.id)})
    except Exception as e:
        logger.error(f"Error reading agent status: {str(e)}")
        return jsonify({"error": "Failed to read status"}), 500


@queues_bp.route('/agent/status', methods=['PUT'])
@require_auth
def update_agent_status():
    """
    The agent's page asks for a status. The answer is the status they have
    now, which the page shows: on a call they stay Busy (reason 'on_call').
    Their page sends this over HTTP, not its socket, so an expired token is
    refreshed and retried; a socket message with an expired token is
    refused without the page hearing, and the page would show the status
    anyway.

    Going available is the whole of it: a waiting caller reaches the agent
    through dispatch's offer (claimed in the database, caller moved into the
    conference on Answer), never by this request taking one. Popping the
    head caller off a queue here, with no claim and no conference, would
    strand them.
    """
    from app.services.agent_presence import STATUSES, request_status
    data = request.get_json(silent=True)
    new_status = data.get('status') if isinstance(data, dict) else None
    # 'leg': Busy only because one of the agent's tabs joined a call it isn't
    # assigned (a backup ring, Whisper, Barge).
    for_leg = isinstance(data, dict) and data.get('for') == 'leg'
    if new_status not in STATUSES:
        return jsonify({"error": "Invalid status"}), 400

    agent_id = request.current_user.id
    try:
        # The call an agent is busy on comes from the call lifecycle, never
        # the request (agent_presence).
        new_status, reason = request_status(agent_id, new_status, for_leg=for_leg)
    except Exception as e:
        logger.error(f"Error updating agent status: {str(e)}")
        return jsonify({"error": "Failed to update status"}), 500

    logger.info(f"Agent {agent_id} status changed to {new_status}")
    answer = {"status": new_status}
    if reason:
        answer["reason"] = reason
    return jsonify(answer)


@queues_bp.route('/agents/scorecards', methods=['GET'])
@require_auth
@require_role(*SUPERVISORY_ROLES)
def get_agent_scorecards():
    """Per-agent performance over a window: the supervisor scorecard feed.

    Uses measured human handling segments, with a non-overlapping legacy
    fallback for calls created before the timeline migration. Agents with no
    handled calls in the window still appear with zeroes.
    """

    period_hours = request.args.get('period_hours', 24, type=int)
    if not period_hours or period_hours < 1 or period_hours > 24 * 90:
        period_hours = 24
    since = datetime.utcnow() - timedelta(hours=period_hours)

    try:
        from app.services.agent_presence import status_through
        from app.services.interaction_timeline import get_agent_performance
        by_agent = get_agent_performance(
            since, workspace_id=request.current_user.workspace_id,
        )

        service = get_queue_service(workspace_id=request.current_user.workspace_id)
        users = User.query.filter(User.is_active == True).order_by(User.name, User.email).all()  # noqa: E712

        scorecards = []
        for u in users:
            row = by_agent.get(u.id)
            presence = service.get_agent_status(str(u.id)) or {}
            status = status_through(service, u.id, presence)
            scorecards.append({
                'user_id': u.id,
                'name': u.name or u.email,
                'email': u.email,
                'role': u.role,
                'status': status,
                'calls_handled': row['calls_handled'] if row else 0,
                'average_handle_time': row['average_handle_time'] if row else 0.0,
                'total_talk_time': row['total_talk_time'] if row else 0,
                'average_sentiment': row['average_sentiment'] if row else None,
                'returned_to_queue': row['returned_to_queue'] if row else 0,
            })

        return jsonify({'period_hours': period_hours, 'agents': scorecards})

    except Exception as e:
        logger.error(f"Error building agent scorecards: {str(e)}")
        return jsonify({"error": "Failed to get scorecards"}), 500


@queues_bp.route('/agent/metrics', methods=['GET'])
@require_auth
def get_agent_metrics():
    """
    Get performance metrics for the current agent
    """
    try:
        agent_id = request.current_user.id
        if not agent_id:
            return jsonify({"error": "User not authenticated"}), 403

        period_hours = request.args.get('period_hours', 24, type=int)

        service = get_queue_service(workspace_id=request.current_user.workspace_id)
        metrics = service.get_agent_metrics(agent_id, period_hours)
        return jsonify(metrics)

    except Exception as e:
        logger.error(f"Error getting agent metrics: {str(e)}")
        return jsonify({"error": "Failed to get metrics"}), 500


@queues_bp.route('/all/status', methods=['GET'])
@require_auth
def get_all_queues_status():
    """
    Get status of all queues
    """
    try:
        redis_client = get_redis_client()
        if not redis_client:
            return jsonify({"error": "Redis not available"}), 503

        # Active queues; the request-scoped auto-filter limits these to the
        # caller's workspace. Key each row by its own workspace, not the
        # caller's: for a platform user (no filter) the
        # list spans workspaces, and reading every row's depth from the
        # caller's ws:1 keys would mislabel every non-default workspace's
        # stats. Workspace users only ever see rows matching their own id.
        from app.services.ws_rooms import ws_key
        queues = Queue.get_active_queues()

        all_status = []
        for q in queues:
            queue_id = q.slug
            queue_key = ws_key(q.workspace_id, f"queue:{queue_id}")
            queue_depth = redis_client.zcard(queue_key)

            # Calculate wait times if there are calls
            calls = redis_client.zrange(queue_key, 0, -1)
            wait_times = []
            now = datetime.utcnow()

            for call_json in calls:
                try:
                    call_data = json.loads(call_json)
                    enqueued = datetime.fromisoformat(call_data.get('enqueued_at', now.isoformat()))
                    wait_times.append((now - enqueued).total_seconds())
                except:
                    continue

            avg_wait = sum(wait_times) / len(wait_times) if wait_times else 0
            longest_wait = max(wait_times) if wait_times else 0

            all_status.append({
                'queue_id': queue_id,
                'name': queue_id.capitalize(),
                'depth': queue_depth,
                'average_wait_seconds': int(avg_wait),
                'longest_wait_seconds': int(longest_wait)
            })

        return jsonify(all_status)

    except Exception as e:
        logger.error(f"Error getting all queues status: {str(e)}")
        return jsonify({"error": "Failed to get queues status"}), 500


@queues_bp.route('/all/calls', methods=['GET'])
@require_auth
def get_all_queued_calls():
    """
    Get all calls currently in queue (waiting, assigned, or urgent)
    Returns calls sorted by urgency (urgent first, then waiting, then assigned)
    """
    try:
        # Query calls that are in queue states
        # Status can be: waiting, assigned
        # urgent is computed dynamically via the is_urgent property
        # A caller being released at the hold cap (end_reason set) is still
        # 'waiting' until their line drops, but nobody can take them.
        queued_calls = Call.query.filter(
            Call.status.in_(['waiting', 'assigned']),
            Call.end_reason.is_(None),
        ).order_by(Call.created_at.asc()).all()

        # Convert to dicts and sort by urgency
        calls_data = []
        for call in queued_calls:
            call_dict = call.to_dict(include_contact=True)
            calls_data.append(call_dict)

        # Sort by urgency: urgent first, then by wait time
        # queue_status will be 'urgent', 'waiting', or 'assigned'
        urgency_order = {'urgent': 0, 'waiting': 1, 'assigned': 2}
        calls_data.sort(key=lambda c: (
            urgency_order.get(c.get('queue_status', 'assigned'), 3),
            -c.get('wait_time_seconds', 0)  # Longer wait = higher priority
        ))

        logger.info(f"Returning {len(calls_data)} queued calls")

        return jsonify({
            'calls': calls_data,
            'total': len(calls_data)
        })

    except Exception as e:
        logger.error(f"Error getting queued calls: {str(e)}")
        return jsonify({"error": "Failed to get queued calls"}), 500


@queues_bp.route('/mock/clear', methods=['POST'])
@require_auth
@block_in_demo_mode
def clear_mock_data():
    """
    Clear all mock/demo calls from queues

    Stays blocked in hosted mode. Keys are ws:{id}:-scoped, so this cannot
    wipe another workspace, but mock tooling on the hosted demo is still a
    state-spam surface; unblocking it for workspace admins is a product
    call, not a safety one.
    """
    try:
        from app.services.ws_rooms import ws_key
        redis_client = get_redis_client()
        user_ws_id = request.current_user.workspace_id
        cleared_count = 0

        # Clear demo calls from all queues
        for queue_id in Queue.get_active_slugs():
            queue_key = ws_key(user_ws_id, f"queue:{queue_id}")

            if redis_client:
                # Get all calls in the queue
                calls = redis_client.zrange(queue_key, 0, -1)

                # Remove only demo/mock calls
                for call_json in calls:
                    try:
                        call_data = json.loads(call_json)
                        call_id = call_data.get('call_id', '')

                        # Check if it's a demo call (starts with demo_ or mock_)
                        if call_id.startswith('demo_') or call_id.startswith('mock_'):
                            redis_client.zrem(queue_key, call_json)
                            cleared_count += 1
                    except Exception as e:
                        logger.warning(f"Error processing call data: {e}")

        logger.info(f"Cleared {cleared_count} mock calls from queues")

        return jsonify({
            'success': True,
            'message': f'Cleared {cleared_count} mock calls from queues',
            'cleared_count': cleared_count
        })

    except Exception as e:
        logger.error(f"Error clearing mock data: {str(e)}")
        return safe_error('Error clearing mock data', e, 500)


@queues_bp.route('/mock/generate', methods=['POST'])
@require_auth
@block_in_demo_mode
def generate_mock_data():
    """
    Generate mock queue data for demos

    Stays blocked in hosted mode: keys are workspace-scoped, but unbounded
    generation is still a state-spam vector on the hosted demo, so
    unblocking is a product call.
    """
    try:
        import random
        import json
        import uuid

        # Try to import Faker, fall back to simple generation if not available
        try:
            from faker import Faker
            fake = Faker()
        except ImportError:
            fake = None

        from app.services.ws_rooms import ws_key
        user_ws_id = request.current_user.workspace_id
        redis_client = get_redis_client()

        if not redis_client:
            logger.error("Redis client not available")
            return jsonify({"error": "Redis not available"}), 503

        # Clear existing queue data
        for queue_id in Queue.get_active_slugs():
            redis_client.delete(ws_key(user_ws_id, f"queue:{queue_id}"))

        # Queue configurations for realistic demo data
        queue_configs = {
            'sales': {
                'min_calls': 3,
                'max_calls': 8,
                'vip_chance': 0.2,
                'reasons': ['Product demo request', 'Pricing inquiry', 'Enterprise upgrade', 'New customer onboarding'],
                'ai_summaries': [
                    'Customer interested in enterprise plan, needs 50+ seats',
                    'Comparing us with Twilio, wants to see AI features',
                    'Existing customer wants to add more agents',
                    'Startup looking for affordable solution'
                ]
            },
            'support': {
                'min_calls': 5,
                'max_calls': 12,
                'vip_chance': 0.15,
                'reasons': ['Technical issue', 'Integration help', 'API question', 'Billing problem', 'Feature request'],
                'ai_summaries': [
                    'WebSocket connection dropping intermittently',
                    'Need help with SWML configuration',
                    'Questions about AI agent capabilities',
                    'Call recording not working properly',
                    'Request for bulk SMS feature'
                ]
            },
            'billing': {
                'min_calls': 2,
                'max_calls': 5,
                'vip_chance': 0.25,
                'reasons': ['Payment failed', 'Invoice question', 'Plan upgrade', 'Refund request'],
                'ai_summaries': [
                    'Credit card declined, needs to update payment method',
                    'Questions about usage charges this month',
                    'Wants to upgrade from Basic to Pro plan',
                    'Requesting refund for accidental double charge'
                ]
            }
        }

        total_calls_generated = 0

        for queue_id, config in queue_configs.items():
            num_calls = random.randint(config['min_calls'], config['max_calls'])

            for i in range(num_calls):
                # Generate realistic wait times (newer calls have shorter wait times)
                wait_minutes = random.uniform(0, 15) * (1 - i/num_calls)

                # Determine priority based on position and randomness
                if i == 0 and random.random() < 0.3:  # First call might be critical
                    priority = 'urgent'
                    priority_score = 1  # For Redis sorting
                elif random.random() < config['vip_chance']:
                    priority = 'high'
                    priority_score = 2  # VIP/High
                elif i < 2:
                    priority = 'high'
                    priority_score = 3
                else:
                    priority = random.choice(['medium', 'medium', 'medium', 'low'])
                    priority_score = 5 if priority == 'medium' else 7

                # Generate customer data
                is_vip = random.random() < config['vip_chance']
                is_returning = random.random() < 0.4

                # Pick reason and AI summary
                reason = random.choice(config['reasons'])
                ai_summary = random.choice(config['ai_summaries'])

                # Generate names and phone numbers
                if fake:
                    customer_name = fake.name()
                    phone_number = fake.phone_number()
                    call_id = f'demo_{queue_id}_{fake.uuid4()[:8]}'
                    account_num = fake.random_number(digits=8) if is_returning else None
                else:
                    # Fallback without Faker
                    first_names = ['John', 'Jane', 'Mike', 'Sarah', 'David', 'Emily', 'Robert', 'Lisa']
                    last_names = ['Smith', 'Johnson', 'Williams', 'Brown', 'Jones', 'Garcia', 'Miller']
                    customer_name = f"{random.choice(first_names)} {random.choice(last_names)}"
                    phone_number = f"+1{random.randint(2000000000, 9999999999)}"
                    call_id = f'demo_{queue_id}_{uuid.uuid4().hex[:8]}'
                    account_num = random.randint(10000000, 99999999) if is_returning else None

                call_data = {
                    'call_id': call_id,
                    'queue_id': queue_id,
                    'priority': priority,
                    'context': {
                        'customer_name': customer_name,
                        'phone_number': phone_number,
                        'reason': reason,
                        'ai_summary': ai_summary,
                        'sentiment': random.choices(
                            ['positive', 'neutral', 'negative'],
                            weights=[0.3, 0.5, 0.2]
                        )[0],
                        'is_vip': is_vip,
                        'is_returning': is_returning,
                        'confidence_score': random.uniform(0.75, 0.98),
                        'extracted_info': {
                            'account_number': account_num,
                            'product_tier': random.choice(['Basic', 'Pro', 'Enterprise']) if is_returning else None,
                            'monthly_spend': random.randint(100, 5000) if is_vip else None
                        },
                        'ai_actions': [
                            {'action': 'greeting', 'result': 'completed'},
                            {'action': 'identity_verification', 'result': 'completed'},
                            {'action': 'issue_categorization', 'result': reason}
                        ]
                    },
                    'caller_info': {
                        'number': phone_number,
                        'name': customer_name
                    }
                }

                # Enqueue the call directly to Redis
                queue_key = ws_key(user_ws_id, f"queue:{queue_id}")

                # Add enqueued_at timestamp
                call_data['enqueued_at'] = datetime.utcnow().isoformat()

                # Add to Redis sorted set with priority_score as score
                redis_client.zadd(queue_key, {json.dumps(call_data): priority_score})

                total_calls_generated += 1

        # Generate some agent status data
        agent_statuses = {
            'agent_sarah': {'status': 'busy', 'current_call': 'call_123', 'queue': 'sales'},
            'agent_john': {'status': 'available', 'queue': 'support'},
            'agent_emily': {'status': 'after-call', 'queue': 'billing'},
            'agent_mike': {'status': 'available', 'queue': 'support'},
            'agent_lisa': {'status': 'break', 'queue': 'sales'}
        }

        for agent_id, status_data in agent_statuses.items():
            redis_client.hset(f'agent:{agent_id}', mapping={
                'status': status_data['status'],
                'last_update': datetime.utcnow().isoformat(),
                'queue': status_data.get('queue', 'general'),
                'current_call': status_data.get('current_call', '')
            })

        # Broadcast the update via WebSocket
        from app.services.callcenter_socketio import broadcast_queue_updates
        broadcast_queue_updates()

        logger.info(f"Generated {total_calls_generated} mock calls across queues")

        # Get queue depths for response
        queue_depths = {}
        for queue_id in queue_configs.keys():
            queue_key = ws_key(user_ws_id, f"queue:{queue_id}")
            depth = redis_client.zcard(queue_key)
            queue_depths[queue_id] = depth

        return jsonify({
            'success': True,
            'message': f'Generated {total_calls_generated} mock calls for demo',
            'queues': queue_depths
        })

    except Exception as e:
        logger.error(f"Error generating mock data: {str(e)}")
        return safe_error('Failed to generate mock data', e)


# =============================================================================
# Agent-facing queue endpoints
# =============================================================================

@queues_bp.route('/my-queues', methods=['GET'])
@require_auth
def get_my_queues():
    """Get the current agent's assigned queues with activation status."""
    try:
        user_id = request.current_user.id
        assignments = QueueAgentAssignment.query.filter_by(user_id=user_id).all()
        return jsonify({
            'queues': [a.to_dict() for a in assignments]
        }), 200
    except Exception as e:
        logger.error(f"Failed to get agent queues: {str(e)}")
        return safe_error('Failed to get agent queues', e, 500)


@queues_bp.route('/my-queues/<int:assignment_id>/activate', methods=['PUT'])
@require_auth
def toggle_queue_activation(assignment_id):
    """Agent toggles their activation for a queue."""
    try:
        user_id = request.current_user.id
        assignment = QueueAgentAssignment.query.filter_by(
            id=assignment_id, user_id=user_id
        ).first()
        if not assignment:
            return jsonify({'error': 'Assignment not found'}), 404

        data = request.get_json() or {}
        assignment.is_activated = data.get('is_activated', not assignment.is_activated)
        db.session.commit()

        # Update Redis agent-queue membership for real-time routing,
        # keyed by the queue row's workspace
        from app.services.ws_rooms import workspace_room, ws_key
        redis_client = get_redis_client()
        if redis_client:
            queue_agents_key = ws_key(
                assignment.queue.workspace_id,
                f"queue_agents:{assignment.queue.slug}",
            )
            if assignment.is_activated:
                redis_client.sadd(queue_agents_key, str(user_id))
            else:
                redis_client.srem(queue_agents_key, str(user_id))

        # Broadcast activation change to the queue's workspace
        from app import socketio
        socketio.emit('agent_queue_activation', {
            'user_id': user_id,
            'queue_slug': assignment.queue.slug,
            'is_activated': assignment.is_activated,
        }, room=workspace_room(assignment.queue.workspace_id))

        return jsonify({'success': True, 'assignment': assignment.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to toggle queue activation: {str(e)}")
        return safe_error('Failed to toggle queue activation', e, 500)


@queues_bp.route('/available', methods=['GET'])
@require_auth
def get_available_queues():
    """Returns the caller's active queues annotated with their assignment state.
    Used by the status dropdown for queue opt-in.

    Scoped to the caller's workspace explicitly, not through the ambient
    auto-filter: a platform user (the hosted operator, or a clone-and-own
    admin) runs unscoped, and an unqualified query would return every
    visitor workspace's cloned queues (the same leak `/config/active`
    guards against). Falls back to the default/template workspace for a
    platform user, which is the single workspace in clone-and-own and the
    canonical queue set in hosted mode."""
    try:
        from app.tenancy import current_workspace_id, DEFAULT_WORKSPACE_ID
        user_id = request.current_user.id
        ws_id = (
            current_workspace_id()
            or request.current_user.workspace_id
            or DEFAULT_WORKSPACE_ID
        )
        queues = (
            Queue.query
            .filter_by(is_active=True, workspace_id=ws_id)
            .order_by(Queue.display_name)
            .all()
        )

        # Build lookup of existing assignments for this user
        assignments = QueueAgentAssignment.query.filter_by(user_id=user_id).all()
        assignment_map = {a.queue_id: a for a in assignments}

        result = []
        for q in queues:
            data = q.to_dict()
            a = assignment_map.get(q.id)
            data['assignment_id'] = a.id if a else None
            data['is_assigned'] = a is not None
            data['is_activated'] = a.is_activated if a else False
            data['skill_level'] = a.skill_level if a else 5
            result.append(data)

        return jsonify({'queues': result}), 200
    except Exception as e:
        logger.error(f"Failed to get available queues: {str(e)}")
        return safe_error('Failed to get available queues', e, 500)


@queues_bp.route('/self-subscribe/<int:queue_id>', methods=['POST'])
@require_auth
def self_subscribe_queue(queue_id):
    """Agent self-subscribes to a queue. Creates assignment if none exists, activates it."""
    try:
        user_id = request.current_user.id
        queue = Queue.query.get(queue_id)
        if not queue:
            return jsonify({'error': 'Queue not found'}), 404
        if not queue.is_active:
            return jsonify({'error': 'Queue is not active'}), 400

        # Find or create assignment
        assignment = QueueAgentAssignment.query.filter_by(
            queue_id=queue_id, user_id=user_id
        ).first()

        if assignment:
            assignment.is_activated = True
        else:
            assignment = QueueAgentAssignment(
                queue_id=queue_id,
                user_id=user_id,
                skill_level=5,
                is_activated=True,
            )
            db.session.add(assignment)

        db.session.commit()

        # Update Redis, keyed by the queue row's workspace
        from app.services.ws_rooms import workspace_room, ws_key
        redis_client = get_redis_client()
        if redis_client:
            redis_client.sadd(
                ws_key(queue.workspace_id, f"queue_agents:{queue.slug}"),
                str(user_id),
            )

        # Broadcast to the queue's workspace
        from app import socketio
        socketio.emit('agent_queue_activation', {
            'user_id': user_id,
            'queue_slug': queue.slug,
            'is_activated': True,
        }, room=workspace_room(queue.workspace_id))

        return jsonify({'success': True, 'assignment': assignment.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to self-subscribe to queue: {str(e)}")
        return safe_error('Failed to self-subscribe to queue', e, 500)


@queues_bp.route('/config/active', methods=['GET'])
def get_active_queue_config():
    """Public endpoint: returns the default workspace's active queues.
    Used by AI agents at startup to build dynamic triage contexts.
    No auth required; internal use only.

    Tenancy: this endpoint is unauthenticated, so the workspace auto-filter
    is off. An unqualified query would return every visitor workspace's
    queue clones too, and the duplicate slugs crash the ai-agents boot
    (ContextBuilder raises on a repeated context name). Pin it to the
    default/template workspace: in clone-and-own that is every queue; in
    hosted mode it is the template set the shared agent process serves
    until the per-request resolution.
    """
    try:
        from app.tenancy import DEFAULT_WORKSPACE_ID
        queues = (
            Queue.query
            .filter_by(is_active=True, workspace_id=DEFAULT_WORKSPACE_ID)
            .order_by(Queue.display_name)
            .all()
        )
        return jsonify({
            'queues': [q.to_dict() for q in queues]
        }), 200
    except Exception as e:
        logger.error(f"Failed to get active queue config: {str(e)}")
        return safe_error('Failed to get active queue config', e, 500)
