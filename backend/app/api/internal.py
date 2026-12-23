"""
Internal endpoints: the private API between the backend and ai-agents.

The ai-agents service uses these routes to fetch the configuration that
shapes each agent (knowledge bases, MCP gateway bindings, per-call tenant
config) and to report what happened on a call (transfer decisions, caller
hangups). They are not for end users. Each is guarded by
:func:`app.utils.webhook_auth.require_internal_auth`, so callers must
present the HTTP Basic credentials ``INTERNAL_AUTH_USER`` /
``INTERNAL_AUTH_PASSWORD`` (falling back to ``WEBHOOK_AUTH_*`` when those
are unset).

Unlike the SignalWire-facing ``/api/webhooks/*`` surface, these routes
always enforce: missing or wrong credentials get 401 regardless of
``WEBHOOK_AUTH_REQUIRED``, because they expose decrypted MCP gateway
credentials. The credentials identify the ai-agents service as a whole;
there is no per-agent authorization on the ``agent_id`` query param.

The ai-agents service sends the credentials as a Basic auth header from
the ``_internal_auth`` helper in ``main_agent.py``.
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from app.models import AgentCollectionAssignment, McpGatewayConfig
from app.utils.demo_config import is_demo_mode
from app.utils.webhook_auth import require_internal_auth

logger = logging.getLogger(__name__)

internal_bp = Blueprint('internal', __name__)


@internal_bp.route('/mcp-gateways', methods=['GET'])
@require_internal_auth
def list_mcp_gateways_for_agent():
    """Return enabled MCP gateway configs for a given agent slug.

    Query params:
        agent_id (required): the agent slug (e.g. ``sales-ai``). Must be
            one of the known slugs in ``ai_control.AI_AGENTS``; anything
            else gets 400.

    Each config is returned in the shape the SDK skill expects (via
    ``McpGatewayConfig.to_skill_config()``), with cleartext credentials.
    The ai-agents service calls this once per agent at boot and feeds
    each config straight into ``agent.add_skill('mcp_gateway', cfg)``.

    Trust boundary:
        The internal credentials (``INTERNAL_AUTH_*``, see the module
        docstring) identify the ai-agents service as one principal, not
        individual agents. Any holder can request any known agent's MCP
        config, by design: the service boots all of its agents from one
        process. Per-agent isolation would need a separate identity per
        agent, which this does not have. The agent_id whitelist below
        rejects arbitrary strings but doesn't change the trust model.
    """
    agent_id = (request.args.get('agent_id') or '').strip()
    if not agent_id:
        return jsonify({'error': 'agent_id query param is required'}), 400

    # Anything but a known agent slug is a typo or a probe: reject it
    # rather than run a DB query for arbitrary input.
    from app.api.ai_control import AI_AGENTS
    known_slugs = {a['id'] for a in AI_AGENTS}
    if agent_id not in known_slugs:
        logger.warning(
            "internal/mcp-gateways: rejected unknown agent_id=%r "
            "(not in known slugs %s)",
            agent_id, sorted(known_slugs),
        )
        return jsonify({'error': 'unknown agent_id'}), 400

    # Tenancy: this is the boot feed for the shared agent process, so it is
    # pinned to the default/template workspace like the other boot feeds.
    # An unscoped query would register every visitor's gateway rows on the
    # shared boot agents. Per-workspace gateways come in the per-request
    # /internal/call-context payload instead.
    from app.tenancy import DEFAULT_WORKSPACE_ID
    rows = McpGatewayConfig.query.filter_by(
        enabled=True, workspace_id=DEFAULT_WORKSPACE_ID
    ).all()
    matched = [
        {
            'id': row.id,
            'name': row.name,
            'config': row.to_skill_config(),
        }
        for row in rows
        if agent_id in (row.bound_agent_ids or [])
    ]
    logger.info(
        "internal/mcp-gateways: agent_id=%s → %d gateway(s)",
        agent_id, len(matched),
    )
    return jsonify({'gateways': matched})


@internal_bp.route('/agent-assignments', methods=['GET'])
@require_internal_auth
def list_agent_assignments():
    """Return all agent-to-knowledge-collection assignments.

    The ai-agents service polls this (30s TTL cache) from its dynamic-config
    callback, so admin KB reassignments apply to new calls without a
    container restart. Every assignment comes in one response, and the agent
    caches the whole map rather than fetching per agent per request.

    The admin-surface ``GET /api/admin/agent-assignments`` is no use to the
    agents: it sits behind user-JWT ``require_auth``, which the service
    can't satisfy.

    Tenancy: the shared agent process serves the default/template
    workspace's KB until the per-request workspace resolution, so the feed
    is pinned to it (an unscoped query would let the last of every
    visitor's clones win). ``collection_name`` here is the search key the
    agents build ``chunks_{name}`` from, so it must be the globally unique
    ``physical_name`` (the display name for migrated default-workspace
    rows), matching what the reindex proxy writes.
    """
    from app.tenancy import DEFAULT_WORKSPACE_ID
    assignments = AgentCollectionAssignment.query.filter_by(
        workspace_id=DEFAULT_WORKSPACE_ID
    ).all()
    return jsonify({
        'assignments': [
            {
                'id': a.id,
                'agent_id': a.agent_id,
                'collection_id': a.collection_id,
                'collection_name': (
                    (a.collection.physical_name or a.collection.name)
                    if a.collection else None
                ),
                'collection_display_name': (
                    a.collection.display_name if a.collection else None
                ),
            }
            for a in assignments
        ]
    })


def _caller_memory(call):
    """Tiered caller-memory block for the call-context payload.

    Includes only what is safe for the agent to *offer* an unverified
    caller: an identity to confirm (greet-as-question, never assert),
    light account shape, and the latest prior interaction's topic and
    outcome. ``Contact.notes`` and ``custom_fields`` are left out on
    purpose: caller ID is spoofable, so curated notes stay off the
    greeting path.

    Must run inside the call's ``workspace_context`` so the Call queries
    are tenant-scoped; the Contact is fetched by primary key and re-checked
    against the call's workspace explicitly.
    """
    from app import db
    from app.models import Call, Contact
    from app.models.callback import Callback

    if not call.contact_id:
        return None, None, None
    contact = db.session.get(Contact, call.contact_id)
    if contact is None or contact.workspace_id != call.workspace_id:
        return None, None, None

    # Phone-shaped or placeholder displays aren't names: the agent must not
    # ask "am I speaking with +1555...?" or "...with My phone?". The demo
    # seed's placeholder is imported so the two can't drift apart.
    #
    # One guarded value feeds both name_known and the emitted name. A
    # contact can have a learned first_name and a placeholder display (the
    # demo seed plus AI enrichment produce exactly that), and the raw
    # display must never reach the caller.
    from app.hosted import hooks
    _SELF_CONTACT_NAME = hooks.self_contact_name()

    def _usable_name(value):
        value = (value or '').strip()
        if not value or (_SELF_CONTACT_NAME and value == _SELF_CONTACT_NAME):
            return None
        compact = value.replace(' ', '').replace('-', '').replace('.', '')
        if value.startswith('+') or compact.isdigit():
            return None
        return value

    offerable_name = (
        _usable_name(contact.computed_display_name)
        or _usable_name(contact.first_name)
    )
    name_known = offerable_name is not None

    # Terminal calls only: "previous calls" means completed interactions.
    # Live or forged 'waiting' rows must not make a first-time caller read
    # as returning.
    prior_calls = Call.query.filter(
        Call.contact_id == contact.id,
        Call.id != call.id,
        Call.status.in_(Call.TERMINAL_STATUSES),
    )
    previous_count = prior_calls.count()
    # The most recent finished call, resolved before the contact block so
    # the language fallback below can read it.
    prior = prior_calls.order_by(Call.created_at.desc()).first()

    contact_block = {
        'id': contact.id,
        'name': offerable_name,
        'first_name': contact.first_name,
        'company': contact.company,
        'account_tier': contact.account_tier,
        'is_vip': bool(contact.is_vip),
        'previous_calls': previous_count,
        'last_interaction_at': (
            contact.last_interaction_at.isoformat()
            if contact.last_interaction_at else None
        ),
        'name_known': name_known,
        # The caller's documented language. The contact's own setting
        # (human-settable) wins, else the language their last call was
        # conducted in. The agent opens in this language when it speaks it.
        'preferred_language': (
            contact.preferred_language
            or (prior.caller_language if prior is not None else None)
        ),
        # The rolling digest. It can be empty for a contact with calls
        # (contacts from before the digest existed); last_interaction below
        # is derived live, so those still get a single-topic greeting.
        'interaction_digest': contact.interaction_digest_list,
    }

    last_block = None
    if prior is not None:
        ctx = prior.ai_context_dict or {}
        parsed = ctx.get('parsed_summary')
        parsed = parsed if isinstance(parsed, dict) else {}
        reason = parsed.get('reason') or ctx.get('reason') or ctx.get('issue')
        # Human-authored wrap-up prose is withheld from injected context
        # (contact_enrichment.injectable_call_summary explains why). The
        # digest and the history index use the same helper, so the three
        # can't disagree on the trust decision.
        from app.services.contact_enrichment import injectable_call_summary
        raw_summary = injectable_call_summary(prior, 280)
        last_block = {
            'ended_at': prior.ended_at.isoformat() if prior.ended_at else None,
            'reason': reason,
            'disposition': prior.disposition_code,
            'summary_short': raw_summary or None,
            'handler': prior.handler_type,
            'caller_language': prior.caller_language,
        }

    cb_block = None
    cb = Callback.find_pending_for_contact(contact.id)
    if cb is not None:
        cb_block = {
            'reason': cb.reason,
            'requested_at': (
                cb.requested_at.isoformat() if cb.requested_at else None
            ),
        }
    return contact_block, last_block, cb_block


@internal_bp.route('/call-context', methods=['GET'])
@require_internal_auth
def get_call_context():
    """Per-request tenant config for the AI agents.

    Query params:
        call_db_id (required): the Call row's DB id, appended to agent URLs
            by the backend's own SWML (``?call_db_id={id}``). Agent routes
            are public, so a bare ``wsid`` param would be forgeable: the
            workspace is resolved server-side from the Call row, and
            nothing in the request is trusted beyond "which call".
        ctk (required): the backend-minted token for that call_db_id.
            Missing or wrong gets 403.

    Returns one payload with everything the dynamic-config callback needs
    to shape the ephemeral agent for the call's workspace:
        workspace_id, queues (active, in-workspace; the triage contexts are
        rebuilt from these per request, so they follow queue changes made
        after boot), kb_assignments {agent_slug: physical collection name},
        mcp_gateways (workspace rows, cleartext creds, the same trust
        boundary as /mcp-gateways above), agent_config (v1: company name
        from the workspace's branding layer), and the caller memory:
        contact (tiered identity block, None when unknown),
        last_interaction (topic/outcome of the most recent prior terminal
        call), open_callback (pending callback reason, if any).

    Unknown call ids get 404, and the agent falls back to its boot/template
    config, which carries no tenant data.
    """
    from app import db
    from app.models import AgentCollectionAssignment as ACA
    from app.models import Call
    from app.models.queue import Queue
    from app.models.system_config import SystemConfig
    from app.tenancy import DEFAULT_WORKSPACE_ID, workspace_context

    raw_id = (request.args.get('call_db_id') or '').strip()
    if not raw_id.isdigit():
        return jsonify({'error': 'call_db_id query param is required'}), 400
    # Confused-deputy guard: call_db_id is a sequential id arriving from a
    # public agent route, so require the backend-minted signature. Without
    # a valid token, refuse rather than leak another workspace's config; the
    # agent then serves the inert template config.
    from app.utils.url_utils import verify_call_context_token
    if not verify_call_context_token(raw_id, request.args.get('ctk')):
        logger.warning("call-context: rejected call_db_id=%s (bad/absent token)", raw_id)
        return jsonify({'error': 'invalid or missing call token'}), 403
    call = db.session.get(Call, int(raw_id))
    if call is None:
        return jsonify({'error': 'unknown call'}), 404

    ws_id = call.workspace_id or DEFAULT_WORKSPACE_ID
    with workspace_context(ws_id):
        # Order by display_name to match the boot feed (Queue.get_active_queues,
        # served at /api/queues/config/active), so the per-request triage
        # rebuild and the template render agree on context and menu order.
        queues = (
            Queue.query.filter_by(is_active=True).order_by(Queue.display_name).all()
        )
        assignments = ACA.query.all()
        gateways = McpGatewayConfig.query.filter_by(enabled=True).all()
        branding = SystemConfig.get_branding_config()
        # Caller memory, so inbound agents don't greet known callers as
        # strangers. None for unknown callers.
        contact_block, last_interaction, open_callback = _caller_memory(call)

    # The deployment's public origin, so the agents build transfer and
    # post-prompt URLs from the value the operator set (SystemConfig or
    # env) rather than from forwarded headers or their own baked env.
    try:
        from app.utils.url_utils import get_base_url
        public_url = get_base_url()
    except RuntimeError:
        public_url = None

    return jsonify({
        'context_version': 1,
        'public_url': public_url,
        'workspace_id': ws_id,
        'call_db_id': call.id,
        'direction': call.direction,
        # The language recorded on this call (set_caller_language), so an
        # agent the caller reaches mid-call carries on in it.
        'caller_language': call.caller_language,
        'contact': contact_block,
        'last_interaction': last_interaction,
        'open_callback': open_callback,
        'queues': [
            {
                'slug': q.slug,
                'display_name': q.display_name,
                'description': q.description,
                'ai_agent_route': q.ai_agent_route,
                'default_priority': q.default_priority,
            }
            for q in queues
        ],
        'kb_assignments': {
            a.agent_id: (a.collection.physical_name or a.collection.name)
            for a in assignments
            if a.collection is not None
        },
        'mcp_gateways': [
            {
                'id': row.id,
                'name': row.name,
                'bound_agent_ids': list(row.bound_agent_ids or []),
                'config': row.to_skill_config(),
            }
            for row in gateways
        ],
        'agent_config': {
            'company_name': (branding or {}).get('product_name'),
        },
    })


# Where a transfer tool actually sent the caller. Persisted as the
# ``ai_transfer`` WebhookEvent so a scenario (or a person reading Call Detail)
# can tell "went to a human instead of the chosen assistant" from "went to the
# assistant and later escalated". Tool names can't tell them apart
# (transfer_to_human falls through to the AI when the caller named no
# option), and neither can Call.queue_id (escalate_to_human sets it too).
TRANSFER_TARGETS = frozenset({'ai_specialist', 'human_queue'})


@internal_bp.route('/transfer-decision', methods=['POST'])
@require_internal_auth
def record_transfer_decision():
    """Record the resolved destination of one transfer tool invocation.

    Body (JSON):
        call_db_id (required): the Call row the agent is handling.
        ctk (required): the backend-minted call-context token. The agent
            routes are public, so the service credential alone does not
            show the request is about a call the sender is handling.
        tool: the SWAIG tool that ran (transfer_to_human, escalate_to_human,
            transfer_to_ai_specialist, ...).
        target: 'ai_specialist' | 'human_queue', where the caller went.
        department, route, source_agent, evidence, fell_through, caller_turn:
            diagnostics, stored as given (caller_turn is the caller's own
            words, already persisted as transcript elsewhere).

    Ordered by created_at these rows are the call's transfer history; the
    harness serves them as ``transfers`` / ``first_transfer_target`` /
    ``final_transfer_target`` and Call Detail's timeline as ``aiTransfers``.
    """
    from app import db
    from app.models import Call, WebhookEvent
    from app.utils.url_utils import verify_call_context_token

    body = request.get_json(silent=True) or {}
    raw_id = str(body.get('call_db_id') or '').strip()
    if not raw_id.isdigit():
        return jsonify({'error': 'call_db_id is required'}), 400
    target = str(body.get('target') or '').strip()
    if target not in TRANSFER_TARGETS:
        return jsonify({'error': f'target must be one of {sorted(TRANSFER_TARGETS)}'}), 400
    tool = str(body.get('tool') or '').strip()[:80]
    if not tool:
        return jsonify({'error': 'tool is required'}), 400

    if not verify_call_context_token(raw_id, body.get('ctk')):
        logger.warning("transfer-decision: rejected call_db_id=%s (bad token)", raw_id)
        return jsonify({'error': 'invalid call token'}), 403
    ctk_verified = True

    call = db.session.get(Call, int(raw_id))
    if call is None:
        return jsonify({'error': 'unknown call'}), 404

    def _text(key, limit=200):
        val = body.get(key)
        return str(val)[:limit] if val is not None else None

    def _int(key):
        try:
            return int(body.get(key)) if body.get(key) is not None else None
        except (TypeError, ValueError):
            return None

    event = WebhookEvent.log_event(
        event_type='ai_transfer',
        payload={
            'tool': tool,
            'target': target,
            'department': _text('department', 60),
            'route': _text('route', 200),
            'source_agent': _text('source_agent', 80),
            'evidence': _text('evidence', 40),
            'fell_through': bool(body.get('fell_through')),
            'caller_turn': _text('caller_turn', 300),
            # Decision order as the agents counted it (carried in global_data
            # across the transfer), so a delayed POST cannot reorder the
            # journey. Consumers sort on (seq, created_at).
            'seq': _int('seq'),
            'decided_at': body.get('decided_at') if isinstance(body.get('decided_at'), (int, float)) else None,
            'ctk_verified': ctk_verified,
        },
        call_id=call.id,
    )
    return jsonify({'ok': True, 'event_id': event.id}), 201


@internal_bp.route('/caller-hung-up', methods=['POST'])
@require_internal_auth
def caller_hung_up():
    """Close a call whose caller hung up while talking to an AI agent.

    SignalWire sends no call-state webhook for an inbound leg answered by a
    SWML script (see call_watchdog), but the ``ai`` verb calls its reserved
    ``hangup_hook`` function whenever an AI session ends, and the hook says
    whether the line is still up. The agents forward only the hooks with
    ``channel_active`` false, which means a hangup, not a handoff (at a
    handoff the hook fires with channel_active true). Without this, a
    caller who hung up while the AI was handing them on would stay
    'ai_active' until the watchdog's age cap, because the post-prompt
    leaves a handed-on call alone.

    Body (JSON):
        call_db_id (required): the Call row the agent was handling.
        call_id (required): the SignalWire leg whose hook fired. It must be
            the call's own leg, so a stale or foreign hook can't close
            another call.
        ctk (required): the backend-minted call-context token.
        agent: the agent class whose session ended (diagnostics).
    """
    from app import db
    from app.models import Call, WebhookEvent
    from app.services.call_watchdog import reap_call
    from app.utils.url_utils import verify_call_context_token

    body = request.get_json(silent=True) or {}
    raw_id = str(body.get('call_db_id') or '').strip()
    leg_id = str(body.get('call_id') or '').strip()
    if not raw_id.isdigit() or not leg_id:
        return jsonify({'error': 'call_db_id and call_id are required'}), 400

    if not verify_call_context_token(raw_id, body.get('ctk')):
        logger.warning("caller-hung-up: rejected call_db_id=%s (bad token)", raw_id)
        return jsonify({'error': 'invalid call token'}), 403

    # Locked like the post-prompt handler's read, so the two serialize: a
    # post-prompt landing after this sees the call ended and leaves it.
    call = (
        db.session.query(Call)
        .filter_by(id=int(raw_id))
        .with_for_update()
        .populate_existing()
        .first()
    )
    if call is None:
        return jsonify({'error': 'unknown call'}), 404
    if call.signalwire_call_sid != leg_id:
        logger.warning(
            "caller-hung-up: call %s is leg %s, not %s; ignored",
            call.id, call.signalwire_call_sid, leg_id,
        )
        return jsonify({'error': 'not this call\'s leg'}), 409

    previous = call.status
    if previous in Call.TERMINAL_STATUSES:
        db.session.commit()
        return jsonify({'ok': True, 'closed': False, 'status': previous}), 200

    # reap_call commits the close while the lock is held; log_event commits
    # too, so it goes after.
    reap_call(call)
    closed = call.status in Call.TERMINAL_STATUSES
    WebhookEvent.log_event(
        event_type='ai_hangup',
        payload={'agent': str(body.get('agent') or '')[:80],
                 'status_before': previous, 'closed': closed},
        call_id=call.id,
    )
    logger.warning(
        "caller-hung-up: call %s %s (was %r; the caller hung up on %s)",
        call.id, 'closed' if closed else 'NOT closed', previous,
        body.get('agent') or 'the AI',
    )
    return jsonify({'ok': True, 'closed': closed, 'status': call.status}), 200


@internal_bp.route('/callbacks', methods=['POST'])
@require_internal_auth
def schedule_callback_for_call():
    """The AI receptionist arranges for the caller to be called back.

    Body (JSON):
        call_db_id, ctk (required): as for /transfer-decision.
        day, time ("HH:MM", 24-hour), in_minutes: when, as the caller put it
            (services/callback_schedule.resolve). None of them: as soon as
            someone is free.
        reason, customer_name, queue_id, language (optional).

    Returns the time as the caller is to hear it (``spoken``, null when they
    named none). A time or number that can't be used is 422 with a ``code``.
    """
    from app import db
    from app.models import Call
    from app.services import callback_schedule
    from app.tenancy import DEFAULT_WORKSPACE_ID, workspace_context
    from app.utils.url_utils import verify_call_context_token

    body = request.get_json(silent=True) or {}
    raw_id = str(body.get('call_db_id') or '').strip()
    if not raw_id.isdigit():
        return jsonify({'error': 'call_db_id is required'}), 400
    if not verify_call_context_token(raw_id, body.get('ctk')):
        logger.warning("callbacks: rejected call_db_id=%s (bad token)", raw_id)
        return jsonify({'error': 'invalid call token'}), 403
    call = db.session.get(Call, int(raw_id))
    if call is None:
        return jsonify({'error': 'unknown call'}), 404

    def _text(key, limit):
        return ' '.join(str(body.get(key) or '').split())[:limit] or None

    with workspace_context(call.workspace_id or DEFAULT_WORKSPACE_ID):
        try:
            zone = callback_schedule.workspace_zone()
            due = callback_schedule.resolve(
                body.get('day'), body.get('time'), body.get('in_minutes'), zone=zone)
            row = callback_schedule.schedule_for_call(
                call, due, reason=_text('reason', 1000),
                caller_name=_text('customer_name', 255), queue_id=_text('queue_id', 50))
        except callback_schedule.CannotSchedule as refused:
            return jsonify({'error': 'cannot schedule', 'code': refused.code}), 422
        return jsonify({
            'callback_id': row.id,
            'scheduled_for': due.isoformat() if due else None,
            'spoken': callback_schedule.spoken(
                due, zone=zone, language=body.get('language')) if due else None,
        }), 200
