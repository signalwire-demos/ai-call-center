"""
AI Call Control and Intervention
Allows supervisors to monitor and control active AI agent calls in real-time
"""

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required
from app.utils.jwt_utils import current_user_id
from app.utils.errors import safe_error
import requests
import os
import logging
import json
import base64
from datetime import datetime
from base64 import b64encode

from app.utils.demo_config import is_demo_mode
from app.utils.decorators import require_auth, require_permission
from app.utils.webhook_auth import require_webhook_auth
from app.utils.rate_limit import rate_limit

logger = logging.getLogger(__name__)

ai_control_bp = Blueprint('ai_control', __name__)


def _workspace_scope_check_by_sid(call_sid):
    """Workspace guard for endpoints keyed on a raw SignalWire call UUID.

    These endpoints act straight on the SignalWire call id, so a
    workspace-bound user could otherwise drive another tenant's live call
    by supplying its UUID. Resolve the sid to our Call row (the lookup runs
    under the caller's g.workspace_id auto-filter, so a foreign workspace's
    call doesn't resolve) and refuse when it doesn't. Platform users
    (workspace NULL) act across workspaces.
    """
    user = request.current_user
    if getattr(user, 'workspace_id', None) is None:
        return None
    from app.models.call import Call
    call = Call.find_by_sid(str(call_sid)) if call_sid else None
    if call is None:
        return jsonify({'error': 'Call not available'}), 404
    return None

# Available AI agents - must match routes in ai-agents/main_agent.py
AI_AGENTS = [
    {
        'id': 'outbound-sales',
        'name': 'Outbound Sales Agent',
        'route': '/outbound-sales',
        'type': 'outbound',
        'description': 'Proactive sales outreach with customer context'
    },
    {
        'id': 'outbound-support',
        'name': 'Outbound Support Agent',
        'route': '/outbound-support',
        'type': 'outbound',
        'description': 'Proactive support follow-up with customer context'
    },
    {
        'id': 'sales-ai',
        'name': 'Sales AI Specialist',
        'route': '/sales-ai',
        'type': 'inbound',
        'description': 'General sales help (designed for inbound transfers)'
    },
    {
        'id': 'support-ai',
        'name': 'Support AI Specialist',
        'route': '/support-ai',
        'type': 'inbound',
        'description': 'General support help (designed for inbound transfers)'
    },
    {
        'id': 'specialist',
        'name': 'AI Specialist (any team)',
        'route': '/specialist',
        'type': 'inbound',
        'description': (
            'Generic specialist for queues without a dedicated agent - persona, '
            'knowledge base and tools resolve per call from the queue'
        )
    },
    {
        'id': 'receptionist',
        'name': 'Receptionist / Triage',
        'route': '/receptionist',
        'type': 'inbound',
        'description': 'Call triage and routing (designed for inbound)'
    },
]

AGENT_ROUTE_MAP = {a['id']: a['route'] for a in AI_AGENTS}

# SignalWire configuration
SIGNALWIRE_SPACE = os.getenv('SIGNALWIRE_SPACE')
SIGNALWIRE_PROJECT_KEY = os.getenv('SIGNALWIRE_PROJECT_ID')
SIGNALWIRE_TOKEN = os.getenv('SIGNALWIRE_API_TOKEN')

def get_signalwire_auth_headers():
    """Get authentication headers for SignalWire API."""
    credentials = f"{SIGNALWIRE_PROJECT_KEY}:{SIGNALWIRE_TOKEN}"
    auth = b64encode(credentials.encode()).decode('ascii')
    return {
        'Content-Type': 'application/json',
        'Authorization': f'Basic {auth}'
    }


@ai_control_bp.route('/active-sessions', methods=['GET'])
@require_auth
@require_permission('can_listen_ai_calls')
def get_active_ai_sessions():
    """
    Get all currently active AI agent calls.
    Returns list of calls with transcription and metadata.
    """
    try:
        # Query SignalWire for active calls
        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls"

        response = requests.get(
            url,
            headers=get_signalwire_auth_headers(),
            params={
                'status': 'in-progress'
            }
        )

        if response.status_code != 200:
            logger.error(f"Failed to fetch active calls: {response.text}")
            return jsonify({'error': 'Failed to fetch active calls'}), 500

        calls_data = response.json()

        # Tenancy: this reads straight from SignalWire, which knows nothing
        # of workspaces, so a workspace-bound user sees only the calls that
        # resolve inside their workspace (the Call lookup runs under their
        # g.workspace_id auto-filter). Platform users see all.
        included_sids = None
        if getattr(request.current_user, 'workspace_id', None) is not None:
            from app.models.call import Call
            included_sids = set()
            sids = [c.get('id') for c in calls_data.get('data', []) if c.get('id')]
            if sids:
                for row in Call.query.filter(Call.signalwire_call_sid.in_(sids)).all():
                    included_sids.add(row.signalwire_call_sid)

        # Filter for AI agent calls and enrich with additional data
        ai_calls = []
        for call in calls_data.get('data', []):
            if included_sids is not None and call.get('id') not in included_sids:
                continue
            to_address = call.get('to', '')

            # Only AI agent calls, recognised by keywords in the address.
            if any(keyword in to_address for keyword in ['/ai-', '/public/ai', 'agent', 'receptionist']):
                # Get transcription for this call
                transcription = get_call_transcription(call['id'])

                # Get current sentiment/status
                call_details = get_call_details(call['id'])

                ai_calls.append({
                    'call_id': call['id'],
                    'from': call.get('from', 'Unknown'),
                    'to': to_address,
                    'ai_agent': extract_agent_name(to_address),
                    'duration': call.get('duration', 0),
                    'start_time': call.get('start_time'),
                    'transcription': transcription,
                    'current_sentiment': call_details.get('sentiment', 0),
                    'can_inject': True,
                    'metadata': call.get('call_state', {})
                })

        return jsonify({
            'success': True,
            'active_ai_calls': ai_calls,
            'count': len(ai_calls)
        })

    except Exception as e:
        logger.error(f"Error fetching active AI sessions: {e}")
        return safe_error('Error fetching active AI sessions', e, 500)


@ai_control_bp.route('/inject-message', methods=['POST'])
@require_auth
@require_permission('can_listen_ai_calls')
@rate_limit('ai-message', 30, 60)
def inject_system_message():
    """
    Inject a system message into an active AI call to redirect its behavior.

    Request body:
    {
        "call_id": "call-uuid",
        "message": "Offer the customer a 20% discount",
        "role": "system"  // optional, defaults to "system"
    }
    """
    try:
        logger.info("AI inject-message request")
        supervisor_id = request.current_user.id
        logger.info(f"Supervisor ID: {supervisor_id}")
        data = request.get_json()
        logger.info(f"Request data: {data}")

        call_id = data.get('call_id')
        message_text = data.get('message')
        role = data.get('role', 'system')  # system, user, or assistant

        logger.info(f"Parsed - call_id: {call_id}, message: {message_text}, role: {role}")

        if not call_id or not message_text:
            logger.error(f"Missing required fields - call_id: {call_id}, message: {message_text}")
            return jsonify({'error': 'call_id and message are required'}), 400

        # A workspace-bound user may steer the AI only on their workspace's calls.
        scope_check = _workspace_scope_check_by_sid(call_id)
        if scope_check:
            return scope_check

        # Log the intervention
        logger.info(f"Supervisor {supervisor_id} injecting message into call {call_id}: {message_text}")

        # Use SignalWire's calling.ai_message command
        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls"

        payload = {
            "id": call_id,
            "command": "calling.ai_message",
            "params": {
                "role": role,
                "message_text": message_text
            }
        }

        response = requests.post(
            url,
            json=payload,
            headers=get_signalwire_auth_headers()
        )

        if response.status_code not in [200, 201, 204]:
            logger.error(f"Failed to inject message: {response.text}")
            return jsonify({
                'error': 'Failed to inject message',
                'details': response.text
            }), 500

        # Audit trail of injections, kept in Redis.
        from app.services.redis_service import get_redis_client
        redis_client = get_redis_client()
        if redis_client:
            injection_record = {
                'call_id': call_id,
                'supervisor_id': supervisor_id,
                'message': message_text,
                'role': role,
                'timestamp': datetime.utcnow().isoformat(),
                'status': 'injected'
            }
            redis_client.lpush(
                f'ai_injection:{call_id}',
                json.dumps(injection_record)
            )

        # The transcript shows what the AI was told, and by whom.
        from app.models import Call
        from app.services.transcript_notes import add_note
        add_note(Call.find_by_sid(call_id), 'ai_instruction', message_text, request.current_user)

        return jsonify({
            'success': True,
            'message': 'System message injected successfully',
            'call_id': call_id,
            'injection_time': datetime.utcnow().isoformat()
        })

    except Exception as e:
        logger.error(f"Error injecting system message: {e}")
        return safe_error('Error injecting system message', e, 500)


@ai_control_bp.route('/injection-history/<call_id>', methods=['GET'])
@require_auth
@require_permission('can_listen_ai_calls')
def get_injection_history(call_id):
    """Get history of all system message injections for a specific call.

    Gated the same as /inject-message: the history is the supervisor
    coaching audit trail (system prompts injected into a running AI
    session), and call ids are guessable.
    """
    scope_check = _workspace_scope_check_by_sid(call_id)
    if scope_check:
        return scope_check
    try:
        from app.services.redis_service import get_redis_client
        redis_client = get_redis_client()

        if not redis_client:
            return jsonify({'history': []})

        history = redis_client.lrange(f'ai_injection:{call_id}', 0, -1)

        # Records are JSON. Older str(dict) records are read with
        # ast.literal_eval, never the builtin eval(), which would execute
        # arbitrary code in supervisor-supplied message text.
        import ast
        injections = []
        for h in history:
            try:
                injections.append(json.loads(h))
            except (ValueError, TypeError):
                try:
                    injections.append(ast.literal_eval(h))
                except (ValueError, SyntaxError):
                    injections.append({'raw': h})

        return jsonify({
            'call_id': call_id,
            'history': injections,
            'count': len(injections)
        })

    except Exception as e:
        logger.error(f"Error fetching injection history: {e}")
        return safe_error('Error fetching injection history', e, 500)


def get_call_transcription(call_id):
    """
    Get real-time transcription for an active call (internal helper only).

    Deliberately not exposed as a route: it would hand live transcripts to
    anyone who guessed a call_id. get_active_ai_sessions calls it.
    """
    try:
        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls/{call_id}/transcription"

        response = requests.get(
            url,
            headers=get_signalwire_auth_headers()
        )

        if response.status_code != 200:
            # Transcription might not be available yet
            return []

        transcription_data = response.json()

        # Format transcription for UI
        messages = []
        for entry in transcription_data.get('transcripts', []):
            messages.append({
                'timestamp': entry.get('timestamp'),
                'speaker': entry.get('speaker', 'unknown'),
                'text': entry.get('text'),
                'confidence': entry.get('confidence', 1.0),
                'sentiment': entry.get('sentiment')
            })

        return messages

    except Exception as e:
        logger.error(f"Error fetching transcription: {e}")
        return []


def get_call_details(call_id):
    """Get detailed call state including sentiment and metadata."""
    try:
        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls/{call_id}"

        response = requests.get(
            url,
            headers=get_signalwire_auth_headers()
        )

        if response.status_code != 200:
            return {}

        call_data = response.json()

        return {
            'sentiment': call_data.get('sentiment', 0),
            'state': call_data.get('state'),
            'duration': call_data.get('duration', 0),
            'metadata': call_data.get('metadata', {})
        }

    except Exception as e:
        logger.error(f"Error fetching call details: {e}")
        return {}


def extract_agent_name(address):
    """Extract friendly agent name from SignalWire address."""
    # /public/ai-sales -> "Sales AI"
    # /ai-support -> "Support AI"
    if '/ai-' in address:
        name = address.split('/ai-')[-1]
        return f"{name.replace('-', ' ').title()} AI"
    elif '/public/' in address:
        name = address.split('/public/')[-1]
        return f"{name.replace('-', ' ').title()}"
    else:
        return address


@ai_control_bp.route('/templates', methods=['GET'])
@jwt_required()
def get_message_templates():
    """
    Get predefined system message templates for quick injection.
    These are common interventions supervisors might need.
    """
    templates = [
        {
            'id': 'offer_discount',
            'label': 'Offer Discount',
            'message': 'The customer qualifies for a special 20% discount today. Mention this and help them complete their purchase.',
            'category': 'sales'
        },
        {
            'id': 'transfer_human',
            'label': 'Transfer to Human',
            'message': 'This customer needs specialized help. Let them know you\'re transferring to a senior specialist and initiate the transfer.',
            'category': 'escalation'
        },
        {
            'id': 'schedule_callback',
            'label': 'Schedule Callback',
            'message': 'Offer to schedule a callback at a convenient time for the customer instead of keeping them on hold.',
            'category': 'service'
        },
        {
            'id': 'apologize_empathize',
            'label': 'Apologize & Empathize',
            'message': 'Acknowledge the customer\'s frustration with genuine empathy. Apologize for any inconvenience and focus on resolving their issue.',
            'category': 'service'
        },
        {
            'id': 'upsell_premium',
            'label': 'Suggest Premium',
            'message': 'Based on the customer\'s needs, our premium plan would be a better fit. Explain the additional benefits they would receive.',
            'category': 'sales'
        },
        {
            'id': 'ask_details',
            'label': 'Gather More Details',
            'message': 'Ask more specific questions about the customer\'s situation to better understand how we can help.',
            'category': 'qualification'
        },
        {
            'id': 'close_sale',
            'label': 'Close the Sale',
            'message': 'The customer seems ready to proceed. Move confidently toward completing the sale and ask for commitment.',
            'category': 'sales'
        },
        {
            'id': 'technical_handoff',
            'label': 'Technical Escalation',
            'message': 'This requires technical expertise beyond your scope. Transfer to our technical support team with full context.',
            'category': 'escalation'
        }
    ]

    return jsonify({
        'templates': templates,
        'categories': ['sales', 'service', 'escalation', 'qualification']
    })


@ai_control_bp.route('/agents', methods=['GET'])
@jwt_required()
def list_ai_agents():
    """Return the list of available AI agents."""
    return jsonify({'agents': AI_AGENTS})


@ai_control_bp.route('/outbound-swml/<int:call_id>', methods=['POST', 'GET'])
@require_webhook_auth
def outbound_ai_swml(call_id):
    """SWML webhook called by SignalWire when the outbound call is answered.

    Looks up the Call record to determine which AI agent to transfer to and
    what context to pass along, then returns SWML that transfers the call
    to the appropriate AI agent URL with encoded context.

    Behind @require_webhook_auth: the SWML embeds the base64
    ai_context_dict (customer data) and call ids are enumerable. The route
    that hands this URL to SignalWire signs it with the WEBHOOK_AUTH creds
    (see signed_webhook_url). Unsigned callers get 401 unless
    WEBHOOK_AUTH_REQUIRED=false selects soft mode.
    """
    from app import db
    from app.models import Call
    from app.utils.url_utils import get_base_url, signed_webhook_url

    logger.info(f"Outbound AI SWML webhook called for call_id={call_id}")

    call = db.session.get(Call, call_id)
    if not call:
        logger.error(f"Call {call_id} not found for outbound SWML")
        return jsonify({
            "version": "1.0.0",
            "sections": {
                "main": [
                    {"play": {"url": "say:Sorry, an error occurred. Please try again later."}},
                    "hangup"
                ]
            }
        })

    agent_type = call.ai_agent_name or 'receptionist'
    agent_route = AGENT_ROUTE_MAP.get(agent_type, f'/{agent_type}')
    context = call.ai_context_dict

    base_url = get_base_url()
    # The agent routes sit at the root of the same public origin (nginx
    # sends /receptionist, /sales-ai, etc. to ai-agents). Carry the signed
    # call_db_id so the outbound agent resolves this workspace's config via
    # call-context, as inbound does; without it the agent would run the
    # template config on the visitor's own call.
    from app.utils.url_utils import call_context_token
    _ctk = call_context_token(call.id)
    agent_url = f"{base_url}{agent_route}?call_db_id={call.id}&ctk={_ctk}"

    # Context rides as a base64 query param (same pattern as queue routing).
    if context:
        # Bound every value so the transfer URL stays under proxy and
        # platform limits, and stamp a context version. Notes get the
        # biggest budget because they are the outbound briefing.
        def _clamp_ctx(key, value):
            if not isinstance(value, str):
                return value
            limit = 400 if key in ('notes', 'additional_context') else 200
            return value if len(value) <= limit else value[:limit - 3] + '...'
        context = {k: _clamp_ctx(k, v) for k, v in context.items()}
        context['ctxv'] = 1
        context_json = json.dumps(context)
        context_b64 = base64.urlsafe_b64encode(context_json.encode()).decode()
        agent_url = f"{agent_url}&ctx={context_b64}"

    # Keys only: the full URL embeds base64 contact context, base64 is
    # encoding rather than redaction, and info logs are kept.
    logger.info(
        "Outbound AI SWML: transferring to %s (ctx keys: %s)",
        agent_route, sorted(context.keys()) if context else [],
    )

    # AMD before the AI transfer, so outbound AI never delivers its pitch to
    # a voicemail greeting. On detect_result, a machine gets a short message
    # and a hangup from /api/swml/voicemail-detected, a fax gets a hangup, and
    # human or unknown goes to the AI agent.
    swml = {
        "version": "1.0.0",
        "sections": {
            "main": [
                # Call-state callbacks are requested on the dial itself
                # (create_call's status_callback).
                "answer",
                {
                    "detect_machine": {
                        "detect_message_end": True
                    }
                },
                {
                    "switch": {
                        "variable": "detect_result",
                        "case": {
                            "machine": [{
                                "transfer": {
                                    "dest": f"{base_url}/api/swml/voicemail-detected?call_db_id={call.id}&ctk={_ctk}"
                                }
                            }],
                            "fax": ["hangup"],
                        },
                        "default": [{
                            "transfer": {
                                "dest": agent_url
                            }
                        }],
                    }
                },
            ]
        }
    }

    return jsonify(swml)


@ai_control_bp.route('/outbound-call', methods=['POST'])
@jwt_required()
def initiate_outbound_ai_call():
    """
    Initiate an outbound call handled by an AI agent.

    This is the "have the AI call me" path. In DEMO_MODE it always dials
    the workspace's own verified number, with a per-hour cap, so a visitor
    can have the demo call them but nobody else.

    Request body:
    {
        "phone": "+1234567890",
        "contact_id": 123,
        "agent_type": "sales",
        "context": {
            "contact_name": "John Doe",
            "account_tier": "enterprise",
            ...
        }
    }
    """
    try:
        from app import db
        from app.models import Call
        from app.services.signalwire_api import get_signalwire_api
        from app.utils.url_utils import get_base_url, signed_webhook_url

        user_id = current_user_id()
        data = request.get_json()

        phone = data.get('phone')
        contact_id = data.get('contact_id')
        agent_type = data.get('agent_type', 'sales')
        context = data.get('context', {})

        # contact_id is client input: resolve it in the caller's workspace
        # before binding it to the Call, and drop a foreign or unknown id.
        # The end-of-call memory writers key off call.contact_id, which must
        # not be steerable across tenants.
        if contact_id:
            from app.models import Contact
            if Contact.query.get(contact_id) is None:
                logger.warning(
                    "outbound-call: dropping unresolvable contact_id %r "
                    "(not in caller's workspace)", contact_id,
                )
                contact_id = None

        # Demo outbound gate: the destination is always the workspace's own
        # verified number. The client can't dial anywhere else and doesn't
        # need to know the full number (the UI only shows it masked).
        from app.utils.demo_config import is_demo_mode
        if is_demo_mode():
            from app.models import User
            from app.hosted import hooks
            caller = User.find_by_id(user_id)
            caller_ws_id = caller.workspace_id if caller else None
            verified = hooks.verified_number(caller_ws_id)
            if not verified:
                return jsonify({
                    'error': 'Link your phone first, then the demo can call you.',
                    'code': 'demo_verify_required',
                }), 403
            phone = verified  # ignore any client-supplied destination in demo
            denial = hooks.outbound_denial(caller_ws_id, phone)
            if denial:
                return jsonify(denial[0]), denial[1]

        if not phone:
            return jsonify({'error': 'phone is required'}), 400

        # The call belongs in the contact's history. With no contact named,
        # link this workspace's contact for that number (the demo's "call me"
        # dials the visitor's own seeded contact). This workspace only: the
        # memory writers key off call.contact_id.
        if not contact_id:
            from app.models import Contact
            from app.tenancy import DEFAULT_WORKSPACE_ID, current_workspace_id
            normalized = Contact.normalize_phone(phone)
            if normalized:
                match = Contact.query.filter_by(
                    phone=normalized,
                    workspace_id=current_workspace_id() or DEFAULT_WORKSPACE_ID,
                ).first()
                if match is not None:
                    contact_id = match.id

        if agent_type not in AGENT_ROUTE_MAP:
            return jsonify({'error': f'Unknown agent type: {agent_type}'}), 400

        logger.info(f"User {user_id} initiating outbound AI call to {phone} with agent {agent_type}")

        # Create the Call row before dialling: its id goes in the SWML URL.
        context['contact_id'] = contact_id
        context['initiated_by'] = user_id
        context['call_type'] = 'outbound_ai'

        call = Call(
            user_id=user_id,
            from_number=os.getenv('SIGNALWIRE_FROM_NUMBER', os.getenv('SIGNALWIRE_PHONE_NUMBER')),
            destination=phone,
            destination_type='phone',
            status='initiated',
            direction='outbound',
            handler_type='ai',
            ai_agent_name=agent_type,
            contact_id=contact_id,
        )
        call.ai_context_dict = context
        db.session.add(call)

        if contact_id:
            from app.models import Contact
            contact = Contact.query.get(contact_id)
            if contact:
                contact.last_interaction_at = datetime.utcnow()
                contact.total_calls = (contact.total_calls or 0) + 1

        db.session.commit()

        # SignalWire fetches this SWML URL when the call is answered. The
        # endpoint carries base64 customer context and sits behind
        # @require_webhook_auth, so the URL is signed: SignalWire replays the
        # embedded Basic creds and the endpoint accepts it.
        base_url = get_base_url()
        swml_url = signed_webhook_url(f"{base_url}/api/ai/outbound-swml/{call.id}")
        status_callback = signed_webhook_url(f"{base_url}/api/webhooks/call-status")

        # Path only: signed_webhook_url embeds Basic credentials.
        logger.info("SWML URL for outbound AI call: /api/ai/outbound-swml/%s", call.id)

        sw_api = get_signalwire_api()
        result = sw_api.create_call(phone, swml_url, status_callback=status_callback)

        call_sid = result.sid
        call.signalwire_call_sid = call_sid
        call.status = 'ai_active'
        db.session.commit()

        # Emit socket event so the dashboard sees this call immediately
        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

        logger.info(f"Outbound AI call initiated: {call_sid} (db id: {call.id})")

        return jsonify({
            'success': True,
            'call_sid': call_sid,
            'call_id': call.id,
            'agent_type': agent_type,
            'destination': phone,
            'status': 'ai_active'
        })

    except Exception as e:
        logger.error(f"Error initiating outbound AI call: {e}", exc_info=True)
        return safe_error('Error initiating outbound AI call', e, 500)


@ai_control_bp.route('/pause/<call_id>', methods=['POST'])
@require_auth
@require_permission('can_listen_ai_calls')
def pause_ai_agent(call_id):
    """
    Temporarily put the AI session on hold so a supervisor can take over.

    The SignalWire AI Session Control REST surface has four verbs:
    ``ai_message``, ``ai_hold``, ``ai_unhold`` and ``ai_stop``. There is no
    ``ai_pause`` or ``ai_resume``. No ``params`` are sent: ai_hold doesn't
    document accepting a reason, and an unsupported param risks a 400.
    """
    scope_check = _workspace_scope_check_by_sid(call_id)
    if scope_check:
        return scope_check
    try:
        payload = {
            "id": call_id,
            "command": "calling.ai_hold",
        }

        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls"
        response = requests.post(
            url,
            json=payload,
            headers=get_signalwire_auth_headers()
        )

        if response.status_code not in [200, 201, 204]:
            return jsonify({'error': 'Failed to pause AI'}), 500

        return jsonify({
            'success': True,
            'message': 'AI agent paused'
        })

    except Exception as e:
        logger.error(f"Error pausing AI: {e}")
        return safe_error('Error pausing AI', e, 500)


@ai_control_bp.route('/resume/<call_id>', methods=['POST'])
@require_auth
@require_permission('can_listen_ai_calls')
def resume_ai_agent(call_id):
    """Resume the AI session after a supervisor took over via /pause.

    Uses ``calling.ai_unhold``, the documented AI Session Control verb (see
    pause_ai_agent).
    """
    scope_check = _workspace_scope_check_by_sid(call_id)
    if scope_check:
        return scope_check
    try:
        payload = {
            "id": call_id,
            "command": "calling.ai_unhold",
        }

        url = f"https://{SIGNALWIRE_SPACE}/api/calling/calls"
        response = requests.post(
            url,
            json=payload,
            headers=get_signalwire_auth_headers()
        )

        if response.status_code not in [200, 201, 204]:
            return jsonify({'error': 'Failed to resume AI'}), 500

        return jsonify({
            'success': True,
            'message': 'AI agent resumed'
        })

    except Exception as e:
        logger.error(f"Error resuming AI: {e}")
        return safe_error('Error resuming AI', e, 500)