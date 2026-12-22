from flask import request, jsonify
from app import db, socketio, redis_client
from app.utils.errors import safe_error
from app.api import calls_bp
from app.models import Call, CallLeg, Transcription
from app.models.user import SUPERVISORY_ROLES
from app.services.signalwire_api import get_signalwire_api
from app.utils.decorators import require_auth, require_permission, require_role, validate_json
from app.utils.demo_config import is_demo_mode, DEMO_BLOCKED_RESPONSE
from app.utils.rate_limit import rate_limit
from app.utils.feature_flags import require_coach_enabled
from app.utils.webhook_auth import internal_service_auth, require_call_token, require_internal_auth
from app.utils.moderation import is_text_acceptable
from app.utils.url_utils import get_base_url, signed_webhook_url
from app.services.queue_service import QueueService
from app.services import cost_service
from datetime import datetime, timedelta
from sqlalchemy import func
import logging
import secrets
import json
import os

logger = logging.getLogger(__name__)


def _require_call_ownership(call, user, allow_demo_ai_view=False):
    """Return an (jsonify, status) abort tuple, or None to allow.

    The /api/calls/<id>/* routes take an enumerable integer id behind
    @require_auth alone, so without this check any authenticated user
    (including a leased demo persona) could read or mutate another
    visitor's call by guessing the id. Reject unless the requester owns the
    call (initiated it or is the assigned agent) or holds supervisor/admin.

    Mirrors call_control._require_call_ownership so the two call-control
    surfaces share one authorization model.

    ``allow_demo_ai_view``: accepted and ignored, kept so callers don't
    break. A hosted visitor holds a supervisory role over their own
    workspace and passes the role check, and tenancy auto-filtering stops
    cross-workspace lookups.
    """
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    role = getattr(user, 'role', '') or ''
    if role in SUPERVISORY_ROLES:
        return None
    if call.assigned_agent_id == user.id or call.user_id == user.id:
        return None
    return jsonify({
        'error': "You don't have access to this call",
        'detail': (
            'Only the call owner or assigned agent (or a supervisor/admin) '
            'can act on this call.'
        ),
    }), 403


@calls_bp.route('/cost-rates', methods=['GET'])
@require_auth
def get_cost_rates():
    """Published list rates the cost estimator uses (SystemConfig pricing.*)."""
    return jsonify({
        'rates': cost_service.get_rates(),
        'disclaimer': 'Estimated at published list rates',
    })


@calls_bp.route('/cost-summary', methods=['GET'])
@require_auth
def get_cost_summary():
    """Today's estimated platform spend across all calls.

    Re-runs the same per-call estimator the call rows embed, so the day
    total always agrees with the line items. Demo-scale query (one day of
    calls); switch to a SQL aggregate if volumes ever matter.
    """
    try:
        since = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        calls = Call.query.filter(
            Call.created_at >= since,
            Call.duration.isnot(None),
            Call.duration > 0,
        ).all()

        total = 0.0
        ai_minutes = 0.0
        human_minutes = 0.0
        for call in calls:
            estimate = cost_service.estimate_call_cost(call)
            if not estimate:
                continue
            total += estimate['total']
            if call.handler_type == 'ai':
                ai_minutes += estimate['minutes']
            else:
                human_minutes += estimate['minutes']

        rates = cost_service.get_rates()
        return jsonify({
            'since': since.isoformat(),
            'call_count': len(calls),
            'total_estimated': round(total, 2),
            'ai_minutes': round(ai_minutes, 1),
            'human_minutes': round(human_minutes, 1),
            'did_monthly': rates['did_monthly'],
            'rates': rates,
            'disclaimer': 'Estimated at published list rates',
        })
    except Exception as e:
        logger.error(f"Failed to build cost summary: {str(e)}")
        return jsonify({'error': 'Failed to build cost summary'}), 500


@calls_bp.route('/<call_sid>/cost', methods=['GET'])
@require_auth
def get_call_cost(call_sid):
    """Line-item cost estimate for one call."""
    call = Call.find_by_sid(call_sid)
    if not call and call_sid.isdigit():
        call = db.session.get(Call, int(call_sid))
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    estimate = cost_service.estimate_call_cost(call)
    if not estimate:
        return jsonify({'error': 'No billable duration on this call yet'}), 404
    return jsonify({
        'call_sid': call.signalwire_call_sid,
        'estimate': estimate,
    })


@calls_bp.route('/initiate', methods=['POST'])
@require_auth
@validate_json('destination', 'destination_type')
def initiate_call():
    """Initiate a new outbound call.

    In DEMO_MODE this is gated to "your own verified number only" (phone
    verification): a persona may dial the number it verified via the pairing
    flow, nothing else. Unverified visitors / non-phone destinations get 403
    'demo_verify_required' / 'demo_blocked' so the UI can prompt to verify.
    """
    logger.info("INITIATE CALL REQUEST")
    try:
        data = request.get_json()
        destination = data.get('destination')
        destination_type = data.get('destination_type')
        auto_transcribe = data.get('auto_transcribe', False)

        logger.info(f"Call params: dest={destination}, type={destination_type}, auto_transcribe={auto_transcribe}")

        # Validate destination type
        if destination_type not in ['phone', 'sip']:
            return jsonify({'error': 'Invalid destination_type. Must be "phone" or "sip"'}), 400

        # Demo outbound gate: phone-to-own-verified-number only. SIP has no
        # number to verify against, so it stays blocked in demo.
        if is_demo_mode():
            if destination_type != 'phone':
                return jsonify(DEMO_BLOCKED_RESPONSE), 403
            from app.hosted import hooks
            denial = hooks.outbound_denial(request.current_user.workspace_id, destination)
            if denial:
                return jsonify(denial[0]), denial[1]

        # Get SignalWire API client
        sw_api = get_signalwire_api()

        # Always use the initial-call SWML which handles everything
        base_url = get_base_url()
        swml_url = f"{base_url}/api/swml/initial-call"

        # Use our own webhook endpoint for call state events
        status_callback = signed_webhook_url(f"{base_url}/api/webhooks/call-status")

        # Create call via SignalWire API (it logs the request, credentials scrubbed)
        sw_call = sw_api.create_call(
            to=destination,
            swml_url=swml_url,
            status_callback=status_callback
        )

        # Extract call_id (SignalWire uses call_id, not call_sid like Twilio)
        call_id = sw_call.sid if hasattr(sw_call, 'sid') else str(sw_call.get('call_id', ''))
        logger.info(f"SignalWire returned call_id: {call_id}")
        logger.info(f"Full SignalWire response object: {sw_call.__dict__ if hasattr(sw_call, '__dict__') else sw_call}")

        # Save call to database
        call = Call(
            user_id=request.current_user.id,
            signalwire_call_sid=call_id,  # Despite the column name, this stores call_id
            destination=destination,
            destination_type=destination_type,
            status='initiated',
            transcription_active=True
        )
        db.session.add(call)
        db.session.commit()

        logger.info(f"Call saved to DB with id={call.id}, signalwire_call_sid={call.signalwire_call_sid}")

        # Emit call initiated event. Rooms are joined as str(user_id):
        # an int here silently targets a room with no members.
        socketio.emit('call_initiated', {
            'call_sid': call_id,  # Frontend expects call_sid but we send call_id
            'destination': destination,
            'user_id': request.current_user.id
        }, room=str(request.current_user.id))

        return jsonify({
            'success': True,
            'call_id': call_id,  # This is the SignalWire call_id that should be used for events
            'call_sid': call_id,  # Keep for compatibility (frontend expects call_sid)
            'destination': destination,
            'status': 'initiated'
        }), 201

    except Exception as e:
        logger.error(f"Failed to initiate call: {str(e)}")
        return safe_error('Failed to initiate call', e, 500)


@calls_bp.route('/<call_sid>/transcription', methods=['PUT'])
@require_auth
@validate_json('action')
def update_transcription(call_sid):
    """Control transcription for an active call."""
    try:
        data = request.get_json()
        action = data.get('action')

        # Validate action
        if action not in ['start', 'stop', 'summarize']:
            return jsonify({'error': 'Invalid action. Must be "start", "stop", or "summarize"'}), 400

        # Find call
        call = Call.find_by_sid(call_sid)
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # Transcription control mutates call state: owner or privileged
        # only.
        owner_check = _require_call_ownership(call, request.current_user)
        if owner_check is not None:
            return owner_check

        # Get SignalWire API client
        sw_api = get_signalwire_api()

        # Handle different actions using direct API calls
        base_url = get_base_url()

        if action == 'start':
            # Start transcription in the call's known language; non-English
            # speech transcribed as en-US comes out garbled.
            from app.services.call_language import derive_call_language
            webhook_url = signed_webhook_url(f"{base_url}/api/webhooks/transcription")
            sw_api.start_transcription(
                call_sid, webhook_url, lang=derive_call_language(call)
            )
        elif action == 'stop':
            # Stop transcription
            sw_api.stop_transcription(call_sid)
        elif action == 'summarize':
            # Request summary
            webhook_url = signed_webhook_url(f"{base_url}/api/webhooks/summary")
            prompt = data.get('prompt', 'Summarize the key points of this conversation.')
            sw_api.summarize_call(call_sid, webhook_url, prompt)

        # Update transcription status in database
        if action == 'start':
            call.transcription_active = True
        elif action == 'stop':
            call.transcription_active = False

        db.session.commit()

        # Emit transcription control event
        socketio.emit('transcription_control', {
            'call_sid': call_sid,
            'action': action
        }, room=call_sid)

        return jsonify({
            'success': True,
            'call_sid': call_sid,
            'action': action,
            'message': f'Transcription {action} successful'
        }), 200

    except Exception as e:
        logger.error(f"Failed to update transcription: {str(e)}")
        return safe_error('Failed to update transcription', e, 500)


@calls_bp.route('/<call_id>', methods=['GET'])
@require_auth
def get_call(call_id):
    """Get call details by database ID or SignalWire call_sid."""
    try:
        # Try to find by database ID first (if numeric), then by SignalWire SID
        call = None
        if call_id.isdigit():
            call = db.session.query(Call).filter_by(id=int(call_id)).first()
        if not call:
            call = Call.find_by_sid(call_id)
        if not call:
            logger.error(f"Call not found in database: {call_id}")
            return jsonify({'error': 'Call not found'}), 404

        # Read gate: owner or privileged (allow_demo_ai_view is ignored).
        owner_check = _require_call_ownership(
            call, request.current_user, allow_demo_ai_view=True
        )
        if owner_check is not None:
            return owner_check

        # Get transcriptions for the call
        transcriptions = Transcription.find_by_call(call.id)

        # Get call dict and add dashboard status
        call_dict = call.to_dict()
        dashboard_status = map_to_dashboard_status(call.status, call.handler_type)
        call_dict['dashboard_status'] = dashboard_status

        return jsonify({
            'call': call_dict,
            'transcriptions': [t.to_dict() for t in transcriptions]
        }), 200

    except Exception as e:
        logger.error(f"Failed to get call details: {str(e)}")
        return safe_error('Failed to get call details', e, 500)


@calls_bp.route('/<call_id>/kb-search', methods=['POST'])
@require_auth
@rate_limit('kb-search', 60, 60)
def kb_search(call_id):
    """KB Factbook: pgvector retrieval over a single collection.

    Body: {query: str, top_k?: int (1-20, default 5)}
    The collection is always derived server-side: the call's queue, its AI
    agent, then that agent's collection assignment (kb_collection_for_queue).
    """
    import requests as http_requests
    from app.services.knowledge import kb_collection_for_queue

    call = None
    if call_id.isdigit():
        call = db.session.query(Call).filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    off = _kb_search_off(call)
    if off:
        return off

    data = request.get_json(silent=True) or {}
    query = (data.get('query') or '').strip()
    top_k = data.get('top_k', 5)
    collection_name = kb_collection_for_queue(call.queue_id, call.workspace_id)

    if not query:
        return jsonify({'error': 'query is required'}), 400
    if not isinstance(top_k, int) or top_k < 1 or top_k > 20:
        top_k = 5

    ai_agents_url = os.getenv('AI_AGENTS_ADMIN_URL', 'http://ai-agents:8081')
    try:
        resp = http_requests.post(
            f"{ai_agents_url}/search",
            auth=internal_service_auth(),
            json={
                'collection_name': collection_name,
                'query': query,
                'top_k': top_k,
            },
            timeout=30,
        )
    except http_requests.RequestException as exc:
        logger.error(f"KB search proxy failed: {exc}")
        return jsonify({'error': 'Search service unavailable'}), 503

    if not resp.ok:
        return jsonify({'error': f'Search service returned {resp.status_code}'}), 502

    return jsonify(resp.json()), 200


@calls_bp.route('/<call_id>/kb-search-from-transcript', methods=['POST'])
@require_auth
@rate_limit('kb-search-transcript', 60, 60)
def kb_search_from_transcript(call_id):
    """KB Factbook: search KB using the last N final caller utterances as the query.

    Body: {n_utterances?: int (1-20, default 5), top_k?: int (1-20, default 5)}
    The collection is always derived server-side: the call's queue, its AI
    agent, then that agent's collection assignment (kb_collection_for_queue).
    Returns {success, collection_name, query, results, [note]}. ``note`` is set
    when there were no caller utterances to derive a query from; results is
    then empty, which is not an error.
    """
    import requests as http_requests
    from app.services.knowledge import kb_collection_for_queue

    call = None
    if call_id.isdigit():
        call = db.session.query(Call).filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404
    off = _kb_search_off(call)
    if off:
        return off

    data = request.get_json(silent=True) or {}
    n_utterances = data.get('n_utterances', 5)
    top_k = data.get('top_k', 5)
    collection_name = kb_collection_for_queue(call.queue_id, call.workspace_id)

    if not isinstance(n_utterances, int) or n_utterances < 1 or n_utterances > 20:
        n_utterances = 5
    if not isinstance(top_k, int) or top_k < 1 or top_k > 20:
        top_k = 5

    rows = (
        db.session.query(Transcription)
        .filter(Transcription.call_id == call.id)
        .filter(Transcription.speaker == 'caller')
        .filter(Transcription.is_final == True)
        .order_by(Transcription.created_at.desc())
        .limit(n_utterances)
        .all()
    )
    utterances = [r.transcript for r in reversed(rows) if r.transcript]
    if not utterances:
        return jsonify({
            'success': True,
            'collection_name': collection_name,
            'query': '',
            'results': [],
            'note': 'No caller utterances yet to derive a query from.',
        }), 200

    query = ' '.join(utterances)

    ai_agents_url = os.getenv('AI_AGENTS_ADMIN_URL', 'http://ai-agents:8081')
    try:
        resp = http_requests.post(
            f"{ai_agents_url}/search",
            auth=internal_service_auth(),
            json={
                'collection_name': collection_name,
                'query': query,
                'top_k': top_k,
            },
            timeout=30,
        )
    except http_requests.RequestException as exc:
        logger.error(f"KB transcript-search proxy failed: {exc}")
        return jsonify({'error': 'Search service unavailable'}), 503

    if not resp.ok:
        return jsonify({'error': f'Search service returned {resp.status_code}'}), 502

    return jsonify(resp.json()), 200


@calls_bp.route('/assist-settings', methods=['GET'])
@require_auth
def assist_rail_settings():
    """The workspace's Agent Assist settings the rail needs (Settings >
    Agent Assist). Not behind the coach flag: knowledge base search uses
    them on deployments without the coach."""
    from app.services.assist_settings import for_agent, get_settings
    return jsonify({'settings': for_agent(get_settings())}), 200


def _kb_search_off(call):
    """403 response when the workspace turned knowledge base search off."""
    from app.services.assist_settings import get_settings
    if get_settings(call.workspace_id)['kb_search']:
        return None
    return jsonify({
        'error': 'Knowledge base search is off for this workspace.',
        'code': 'kb_search_off',
    }), 403


def _coach_call_lookup(call_id):
    """Shared helper for the coach/* endpoints: resolve a call by id-or-SID
    and enforce the "this is your call" gate. Returns (call, user, error_response).
    On the happy path ``error_response`` is None.
    """
    call = None
    if call_id.isdigit():
        call = db.session.query(Call).filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call:
        return None, None, (jsonify({'error': 'Call not found'}), 404)

    user = request.current_user
    # A strict 'admin' check, not SUPERVISORY_ROLES: the intent is "only the
    # agent on this call", with an admin bypass. Hosted visitors don't need
    # it: in the demo they are the assigned agent, and this check is what
    # keeps one visitor's coach requests off another visitor's call.
    is_admin = getattr(user, 'role', None) == 'admin'
    if not is_admin and call.assigned_agent_id != user.id:
        return None, None, (jsonify({
            'error': 'Only the assigned agent on this call can control Assist.',
        }), 403)
    return call, user, None


def _coach_start_denied(call):
    """A hosted build's limit on starting the coach (it is billed per
    minute): ``(body, status)`` when this call's workspace has had its
    share, else None. Ask only when about to start it: asking is what a
    hosted build counts, once per call."""
    from app.hosted import hooks
    return hooks.coach_start_denial(call.workspace_id, call.signalwire_call_sid)


def _coach_busy():
    return jsonify({
        'error': 'Assist is already changing. Try again in a moment.',
        'code': 'coach_busy',
    }), 409


def _coach_mode_locked_for(user, call):
    """403 response when the workspace set "agents can change the mode" off
    and this user isn't on the admin surface; None otherwise."""
    from app.models.user import ADMIN_SURFACE_ROLES
    from app.services.assist_settings import get_settings
    if getattr(user, 'role', None) in ADMIN_SURFACE_ROLES:
        return None
    if get_settings(call.workspace_id)['agents_can_change_mode']:
        return None
    return jsonify({
        'error': 'Your admin sets the Assist mode for every call.',
        'code': 'coach_mode_locked',
    }), 403


@calls_bp.route('/<call_id>/coach/attach', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_attach(call_id):
    """AI Coach (sidecar) attach: start the sidecar with the given mode.

    Body: ``{mode: 'on_request' | 'auto'}``. Attaching in the mode that is
    already on does nothing. A different mode stops the sidecar we attached
    and starts a new one with the new prompt (a sidecar can't be
    reconfigured in place). See ``coach.attach_sidecar_to_call``.

    Authorization:
      - Capability gate: ``can_use_coach`` (admin-set, defaults vary by role)
      - Ownership gate: only the call's assigned agent (or any admin)

    Returns 202: sidecar attach is async; the next ``coaching_suggestion``
    event is the agent's confirmation it's live.
    """
    from app.services.coach import (
        VALID_MODES, clear_opted_out, get_attached_state, is_active_mode, mode_change_lock,
    )
    from app.services import call_transport
    from app.utils.url_utils import get_base_url

    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    mode = (data.get('mode') or '').strip()
    if mode not in VALID_MODES:
        return jsonify({
            'error': f'mode must be one of {VALID_MODES}',
        }), 400
    if not is_active_mode(mode):
        # 'off' isn't an attach; /detach does that. Reject explicitly so
        # client bugs don't quietly leave a stale sidecar attached.
        return jsonify({
            'error': "Use POST /coach/detach to turn Assist off.",
        }), 400
    locked = _coach_mode_locked_for(user, call)
    if locked:
        return locked

    with mode_change_lock(call.signalwire_call_sid) as held:
        if not held:
            return _coach_busy()
        denied = _coach_start_denied(call)
        if denied:
            # Refused, so this agent gets none: and one the call's previous
            # agent left (a handoff whose cleanup failed) must not keep
            # running, and billing, either. Their own stays as it is.
            state = get_attached_state(call.signalwire_call_sid)
            if state and str(state.get('agent_id')) != str(user.id):
                try:
                    call_transport.detach_sidecar(call)
                except Exception as e:
                    logger.warning(f"coach_attach: previous agent's sidecar on "
                                   f"{call.signalwire_call_sid} not stopped: {e}")
            return jsonify(denied[0]), denied[1]
        try:
            # Straight to attach, never detach-then-attach: detach restores
            # live_transcribe, so the pair would flip the transcriber twice.
            # attach_sidecar handles a mode switch itself.
            call_transport.attach_sidecar(
                call=call,
                agent=user,
                mode=mode,
                queue_slug=call.queue_id or '',
                base_url=get_base_url(),
            )
        except Exception as e:
            logger.error(
                f"coach_attach: failed for call {call.signalwire_call_sid}: {e}",
                exc_info=True,
            )
            # No 'detail': the message above is what the agent needs, and the
            # exception is already logged with a traceback.
            return jsonify({
                'error': "Couldn't start Assist. Try again in a moment.",
            }), 502
        clear_opted_out(call.signalwire_call_sid)
    return jsonify({
        'success': True,
        'mode': mode,
        'message': f'Coach attached in {mode} mode.',
    }), 202


@calls_bp.route('/<call_id>/coach', methods=['GET'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_state(call_id):
    """The coach mode currently attached to this call: ``{mode, changing,
    settings}``, where mode is ``off``, ``on_request`` or ``auto`` and
    ``changing`` says another coach change is still running. Lets the
    agent's panel show the real state after a reload or after switching
    between calls, instead of assuming ``off`` while a sidecar is still
    running."""
    from app.services.coach import get_attached_state, mode_change_in_progress
    from app.services.assist_settings import for_agent, get_settings

    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err
    state = get_attached_state(call.signalwire_call_sid) or {}
    if call.assigned_agent_id == user.id and state and str(state.get('agent_id')) != str(user.id):
        state = {}  # the previous agent's, not this agent's Assist
    return jsonify({
        'mode': state.get('mode') or 'off',
        'changing': mode_change_in_progress(call.signalwire_call_sid),
        'settings': for_agent(get_settings(call.workspace_id), call.workspace_id),
    }), 200


@calls_bp.route('/<call_id>/coach/auto', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_auto(call_id):
    """Apply the workspace's default coach mode to this call, once.

    The Assist rail calls this when it opens on a live call. It attaches the
    default mode (Settings > Agent Assist) once per agent on the call, and
    only for the call's assigned agent, unless a sidecar is already attached
    or the agent turned the coach off on this call. Returns
    ``{mode, settings, auto_attached}``, plus ``starting: true`` when another
    coach change holds the call's lock (a second tab, the rail mounting
    twice, an agent's click): the rail then reads ``GET /coach`` until the
    mode lands. A failed
    attach reports ``mode: off`` with the error, and the agent can still
    turn it on.
    """
    from app.services import call_transport
    from app.services.coach import (
        claim_auto_start, get_attached_state, is_opted_out, mode_change_lock,
        release_auto_start,
    )
    from app.services.assist_settings import for_agent, get_settings
    from app.utils.url_utils import get_base_url

    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err
    sid = call.signalwire_call_sid
    settings = get_settings(call.workspace_id)
    public = for_agent(settings, call.workspace_id)

    def answer(mode, **extra):
        return jsonify({'mode': mode, 'settings': public, 'auto_attached': False, **extra}), 200

    with mode_change_lock(sid) as held:
        if not held:
            state = get_attached_state(sid) or {}
            return answer(state.get('mode') or 'off', starting=True)
        state = get_attached_state(sid)
        if state and (call.assigned_agent_id != user.id or str(state.get('agent_id')) == str(user.id)):
            return answer(state.get('mode'))
        # No sidecar, or one left from the call's previous agent (a handoff):
        # the call's agent gets their own, or none (call_handoff).
        default_mode = settings['default_mode']
        if (default_mode == 'off' or call.assigned_agent_id != user.id or is_opted_out(sid)
                or not claim_auto_start(sid, user.id)):
            if state:
                try:
                    call_transport.detach_sidecar(call)
                except Exception as e:
                    logger.warning(f"coach_auto: previous agent's sidecar on {sid} not stopped: {e}")
            return answer('off')
        denied = _coach_start_denied(call)
        if denied:
            release_auto_start(sid, user.id)
            if state:
                # The previous agent's, left by a handoff: it must not keep
                # running, and billing, because this agent's was refused.
                try:
                    call_transport.detach_sidecar(call)
                except Exception as e:
                    logger.warning(f"coach_auto: previous agent's sidecar on {sid} not stopped: {e}")
            return answer('off', error=denied[0].get('error'), code=denied[0].get('code'))
        try:
            call_transport.attach_sidecar(
                call=call,
                agent=user,
                mode=default_mode,
                queue_slug=call.queue_id or '',
                base_url=get_base_url(),
            )
        except Exception as e:
            logger.error(f"coach_auto: attach failed for call {sid}: {e}", exc_info=True)
            release_auto_start(sid, user.id)
            return answer('off', error="Couldn't start Assist. Turn it on from the Assist rail.")
    return jsonify({'mode': default_mode, 'settings': public, 'auto_attached': True}), 200


@calls_bp.route('/<call_id>/coach/detach', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_detach(call_id):
    """Detach the AI Coach sidecar from this call.

    Idempotent: no error when nothing's attached. Returns 200 even on
    SignalWire-side detach failure, because from the agent's perspective
    "stop coaching" is fire-and-forget and they don't need to retry. The one
    refusal is 409 ``coach_busy`` while another coach change on the call is
    still running.
    """
    from app.services import call_transport
    from app.services.coach import mode_change_lock, set_opted_out

    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err
    locked = _coach_mode_locked_for(user, call)
    if locked:
        return locked

    with mode_change_lock(call.signalwire_call_sid) as held:
        if not held:
            return _coach_busy()
        # The agent decided for this call: the workspace default must not
        # turn the coach back on (POST /coach/auto) when the rail reloads.
        set_opted_out(call.signalwire_call_sid)
        from app.services.coach import get_attached_state
        stopping = (get_attached_state(call.signalwire_call_sid) or {}).get('generation')
        try:
            call_transport.detach_sidecar(call)
        except Exception as e:
            # Log but don't surface: detach failures are not actionable for
            # the agent; the sidecar will auto-terminate on call end anyway.
            logger.warning(
                f"coach_detach: SignalWire detach failed for "
                f"{call.signalwire_call_sid}: {e}"
            )
        # What Assist had open or prepared goes with it. After the stop, not
        # before: a tool call already on its way finds no sidecar on record
        # and does nothing (assist_tools.run_for_sidecar).
        from app.services import assist_tools
        assist_tools.clear_panels(
            call, generation=stopping,
            agent_id=user.id if call.assigned_agent_id == user.id else None)

    return jsonify({'success': True, 'mode': 'off'}), 200


@calls_bp.route('/<call_id>/assist/panels', methods=['GET'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def assist_panels(call_id):
    """What Assist's tools have opened on this call (its widget), oldest
    first, so a reload shows them again."""
    from app.services import assist_tools

    call, _user, err = _coach_call_lookup(call_id)
    if err:
        return err
    return jsonify({'panels': assist_tools.list_panels(call)}), 200


@calls_bp.route('/<call_id>/assist/panels/<panel_id>/confirm', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def assist_panel_confirm(call_id, panel_id):
    """The agent confirms an action Assist prepared: it runs now. 200 with
    the panel and its outcome (``confirmed`` or ``failed``); 404 when it is
    gone, 409 when it was already handled or is running."""
    from app.services import assist_tools

    call, _user, err = _coach_call_lookup(call_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    prep = body.get('prep') if isinstance(body.get('prep'), str) else None
    panel, error = assist_tools.confirm_panel(call, panel_id, prep, automatic=body.get('automatic') is True)
    if panel is None:
        return jsonify({'error': error}), 404
    if error:
        return jsonify({'error': error, 'panel': panel}), 409
    return jsonify({'panel': panel}), 200


@calls_bp.route('/<call_id>/assist/panels/<panel_id>/done', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def assist_panel_done(call_id, panel_id):
    """The agent's desktop reports what became of a call control it took
    on with /confirm (hold, record, translate: it runs those itself)."""
    from app.services import assist_tools

    call, _user, err = _coach_call_lookup(call_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    panel = assist_tools.finish_control(
        call, panel_id, body.get('prep') if isinstance(body.get('prep'), str) else None,
        bool(body.get('ok')), body.get('error') if isinstance(body.get('error'), str) else None)
    if panel is None:
        return jsonify({'error': 'That is no longer open.'}), 404
    return jsonify({'panel': panel}), 200


@calls_bp.route('/<call_id>/assist/panels/<panel_id>/dismiss', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def assist_panel_dismiss(call_id, panel_id):
    """The agent says "not now" to an action Assist prepared."""
    from app.services import assist_tools

    call, _user, err = _coach_call_lookup(call_id)
    if err:
        return err
    panel = assist_tools.dismiss_panel(call, panel_id)
    if panel is None:
        return jsonify({'error': 'That is no longer open.'}), 404
    return jsonify({'panel': panel}), 200


@calls_bp.route('/<call_id>/coach/ask', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_ask(call_id):
    """AI Coach (sidecar) ask endpoint: agent-initiated suggestion request.

    Used by the LiveCallTab Coach panel when the panel is in ``on_request``
    mode. Body: ``{question: str}``. Returns 202 with a locally-generated
    ``ask_id``; the actual answer arrives async via the sidecar webhook
    (``/api/webhooks/sidecar/events``) and gets pushed to the agent's
    call room as a ``coaching_suggestion`` event with kind=``ask_answer``.

    Authorization: only the call's currently-assigned agent (or admin)
    may ask. Observers and unrelated users get 403.

    Correlation: pushes the ask to a per-call Redis FIFO list so the
    webhook can pop-and-attach when the matching answer arrives.
    """
    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    question = (data.get('question') or '').strip()
    if not question:
        return jsonify({'error': 'question is required'}), 400
    if len(question) > 2000:
        return jsonify({'error': 'question is too long (max 2000 chars)'}), 400

    # Our id for this ask, which the agent's panel knows. The sidecar gives
    # the ask its own id (on its ask_request and ask_answer events); the
    # sidecar webhook pairs the two through the pending list below.
    ask_id = secrets.token_urlsafe(12)
    pending_entry = {
        'ask_id': ask_id,
        'question': question,
        'agent_user_id': user.id,
        'ts': datetime.utcnow().isoformat(),
    }

    # Push to per-call FIFO so the answer can be matched. Best-effort: if
    # Redis is down we still send the ask, just lose correlation metadata.
    try:
        from app.services.redis_service import get_redis_client
        r = get_redis_client()
        if r is not None:
            key = f"coach_pending_asks:{call.signalwire_call_sid}"
            r.rpush(key, json.dumps(pending_entry))
            # Cap pending depth (a chatty agent shouldn't OOM Redis) and
            # expire so finished calls don't leak keys.
            r.ltrim(key, -20, -1)
            r.expire(key, 3600)
    except Exception as e:
        logger.warning(
            f"coach_ask: failed to push pending entry to Redis (non-fatal): {e}"
        )

    # Fire the ask. The answer arrives later via webhook.
    try:
        sw_api = get_signalwire_api()
        sw_api.ask_ai_sidecar(
            call.signalwire_call_sid, question, ask_id=ask_id,
        )
    except Exception as e:
        logger.error(
            f"coach_ask: SignalWire ask failed for call "
            f"{call.signalwire_call_sid}: {e}"
        )
        # No 'detail': the message above is what the agent needs, and the
        # exception is already logged.
        return jsonify({
            'error': 'Assist is unavailable right now. Try again in a moment.',
        }), 502

    logger.info(
        f"Coach ask sent: call={call.signalwire_call_sid} "
        f"agent={user.id} ask_id={ask_id} q='{question[:80]}'"
    )
    return jsonify({
        'success': True,
        'ask_id': ask_id,
        'message': 'Coach is thinking. Answer will arrive in the panel shortly.',
    }), 202


@calls_bp.route('/<call_id>/coach/suggest', methods=['POST'])
@require_coach_enabled
@require_auth
@require_permission('can_use_coach')
def coach_suggest(call_id):
    """Ask the coach for a suggestion now: "Suggest next" and the rail's
    other quick requests and typed questions.

    Body: ``{question?: str, request_id?: str}`` (default question: what
    to say or do next). Sent as a ``calling.ai_sidecar.poke``: the question
    joins the sidecar's conversation marked [AGENT REQUEST <request_id>] and
    forces an evaluation, and the coach prompt says such a request is always
    answered, starting with that tag. The answer arrives as an ordinary
    ``insight``; the sidecar webhook strips the tag and emits it as
    ``request_id`` so the panel can tell the answer from other advice. The
    client may choose the id (so an answer can't beat the response to it);
    one is generated otherwise. (Not ``calling.ai_sidecar.ask``: on a live
    call an ask is picked up and never answered, with no error event.
    /coach/ask stays for when that works.)
    """
    from app.services.coach import REQUEST_TAG_RE, agent_request_text

    call, user, err = _coach_call_lookup(call_id)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    question = (data.get('question') or 'What should I say or do next?').strip()
    if len(question) > 2000:
        return jsonify({'error': 'question is too long (max 2000 chars)'}), 400
    request_id = (data.get('request_id') or '').strip()
    if request_id and not REQUEST_TAG_RE.match(request_id):
        return jsonify({'error': 'request_id must look like r followed by 4-12 lowercase letters or digits'}), 400
    if not request_id:
        request_id = 'r' + secrets.token_hex(4)

    try:
        get_signalwire_api().poke_ai_sidecar(
            call.signalwire_call_sid, agent_request_text(question, request_id),
        )
    except Exception as e:
        logger.error(f"coach_suggest: poke failed for call {call.signalwire_call_sid}: {e}")
        return jsonify({'error': 'Assist is unavailable right now. Try again in a moment.'}), 502

    logger.info(
        f"Coach suggestion requested: call={call.signalwire_call_sid} agent={user.id} "
        f"request={request_id} q='{question[:80]}'"
    )
    return jsonify({'success': True, 'request_id': request_id}), 202


@calls_bp.route('', methods=['GET'])
@calls_bp.route('/', methods=['GET'])
@require_auth
def list_calls():
    """List all calls for the current user or agent."""
    try:
        # Get pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 100, type=int)  # Increased for dashboard
        search = request.args.get('search', '').strip()

        # Get status filters (can be multiple): ?status=waiting&status=ai_active,
        # and a comma-joined value counts as several.
        status_filters = [s.strip() for value in request.args.getlist('status')
                          for s in value.split(',') if s.strip()]
        agent_id = request.args.get('agent_id', type=int)  # Filter by assigned agent

        # Query calls for the user
        from app import db
        from app.models.transcription import Transcription

        # Dashboard status names: each matches the status of the same name
        # (added in the loop below) and the older ones it stands for. The name
        # itself has to match: a call an agent is talking on has status
        # 'active', and the desktop's reload of its live calls, and the
        # contact page's End, both need it listed. Without it End hangs up
        # only the agent's line and the caller goes back in the queue.
        status_mapping = {
            'waiting': ['created', 'ringing'],
            'ai_active': [],
            'active': ['answered'],
            'completed': ['ended'],
        }

        # An ai_active request from a supervisory role lists every AI call in
        # scope (no user_id filter); everyone else sees only their own calls.
        # The unfiltered list carries full transcripts, and a regular agent
        # should not see calls they're not on.
        role = request.current_user.role or ''
        show_all_ai = status_filters and 'ai_active' in status_filters and (
            role in SUPERVISORY_ROLES
        )
        if show_all_ai:
            # Unfiltered within the caller's scope: a hosted 'visitor' has
            # supervisory reach over their own workspace only, so the
            # tenancy auto-filter keeps this to their rows; clone-and-own
            # admins and supervisors see all.
            query = db.session.query(Call)
        else:
            # The user's own calls: the ones they placed, and the ones they're
            # handling (a queue call is owned by the workspace's account, not
            # by the agent it was routed to).
            me = request.current_user.id
            query = db.session.query(Call).filter(
                db.or_(Call.user_id == me, Call.assigned_agent_id == me))

        # Apply status filters if provided
        if status_filters:
            internal_statuses = []
            for status in status_filters:
                internal_statuses.append(status)
                internal_statuses.extend(status_mapping.get(status, []))

            if internal_statuses:
                matches = Call.status.in_(internal_statuses)
                if 'waiting' in status_filters:
                    # A call still being set up ('created', 'ringing') is a
                    # waiting caller only if it is in a queue. One ringing in
                    # to the AI, or an agent's own dial going out, would
                    # otherwise count on the Queue tab until it was answered.
                    setting_up = [s for s in status_mapping['waiting']
                                  if s not in status_filters]
                    matches = db.and_(matches, db.or_(
                        Call.status.notin_(setting_up),
                        db.and_(Call.queue_id.isnot(None), Call.queue_id != '')))
                query = query.filter(matches)

        # Filter by assigned agent if provided
        if agent_id:
            query = query.filter(Call.assigned_agent_id == agent_id)

        # Add search functionality
        if search:
            # Search in destination, status, summary, and transcription content
            query = query.outerjoin(Transcription).filter(
                db.or_(
                    Call.destination.ilike(f'%{search}%'),
                    Call.status.ilike(f'%{search}%'),
                    Call.summary.ilike(f'%{search}%'),
                    Transcription.transcript.ilike(f'%{search}%')
                )
            ).distinct()

        calls = query.order_by(Call.created_at.desc()) \
                    .paginate(page=page, per_page=per_page, error_out=False)

        # Prepare call data with transcription content
        calls_data = []
        for call in calls.items:
            call_dict = call.to_dict()

            # Map internal status to dashboard status
            dashboard_status = map_to_dashboard_status(call.status, call.handler_type)
            call_dict['dashboard_status'] = dashboard_status

            # Add full transcript for search purposes
            if call.transcriptions:
                full_transcript = Transcription.get_full_transcript(call.id)
                call_dict['full_transcript'] = full_transcript

                # Get transcription messages for display
                transcriptions = Transcription.find_by_call(call.id)
                call_dict['transcription'] = [
                    {
                        'speaker': t.speaker or 'unknown',
                        'text': t.transcript,
                        'timestamp': t.created_at.isoformat() if t.created_at else None
                    }
                    for t in transcriptions
                ]
            else:
                call_dict['full_transcript'] = ''
                call_dict['transcription'] = []

            calls_data.append(call_dict)

        return jsonify({
            'calls': calls_data,
            'total': calls.total,
            'page': page,
            'per_page': per_page,
            'pages': calls.pages
        }), 200

    except Exception as e:
        logger.error(f"Failed to list calls: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to list calls', e, 500)


def map_to_dashboard_status(internal_status, handler_type=None):
    """Map internal call status to dashboard status. ``handler_type`` (the
    call's) tells an answered call a person has from one the AI has."""
    if internal_status == 'answered' and handler_type == 'human':
        # The map below would show it as ai_active, a person's call read as
        # the AI's in the lists.
        return 'active'
    status_map = {
        'created': 'waiting',
        'ringing': 'waiting',
        'initiated': 'waiting',
        # AI handoffs set ai_active explicitly (swml.py, ai_control.py); an
        # answered call whose handler isn't known keeps this older reading.
        'answered': 'ai_active',
        'ended': 'completed',
        'completed': 'completed'
    }
    return status_map.get(internal_status, internal_status)


@calls_bp.route('/<call_id>/end', methods=['POST'])
@require_auth
def end_call(call_id):
    """End an active call by database ID or SignalWire call_sid."""
    logger.info(f"END CALL REQUEST: call_id={call_id}")
    logger.info(f"Current user: {request.current_user.id if request.current_user else 'None'}")

    try:
        # Try to find by database ID first (if numeric), then by SignalWire SID
        call = None
        if call_id.isdigit():
            # Numeric ID - try database lookup first
            call = db.session.query(Call).filter_by(id=int(call_id)).first()

        if not call:
            # Try by SignalWire call SID (handles "call-xxxxx" format)
            call = Call.find_by_sid(call_id)
        logger.info(f"Found call in DB: {call.to_dict() if call else 'NOT FOUND'}")

        if not call:
            logger.error(f"Call not found in database: {call_id}")
            return jsonify({'error': 'Call not found'}), 404

        # Ending a call is a mutation: owner or privileged only.
        owner_check = _require_call_ownership(call, request.current_user)
        if owner_check is not None:
            return owner_check

        logger.info(f"Attempting to end call via SignalWire API: {call.signalwire_call_sid}")

        # On purpose: the after-conference decision (queue_dispatch) puts a
        # caller whose agent's line merely dropped back in the queue, so it
        # needs to know this one was ended by the agent.
        from app.services.redis_service import get_redis_client
        intent_redis = get_redis_client()
        if intent_redis is not None and call.signalwire_call_sid:
            try:
                intent_redis.set(f"call_end_intent:{call.signalwire_call_sid}", '1', ex=60 * 60)
            except Exception as e:
                logger.warning(f"end_call: could not record the end for {call.signalwire_call_sid}: {e}")

        # Try to end via SignalWire API, but don't fail if call already ended on their side
        sw_api_error = None
        try:
            sw_api = get_signalwire_api()
            result = sw_api.end_call(call.signalwire_call_sid)
            logger.info(f"SignalWire API response: {result}")
        except Exception as sw_err:
            # Call may already be ended on SignalWire's side; still update our state
            sw_api_error = str(sw_err)
            logger.warning(f"SignalWire end_call failed (call may already be ended): {sw_api_error}")

        # The agent explicitly pressed the hangup button (this endpoint is
        # only hit from the agent's UI), so claim the hangup_direction on
        # their behalf, but only if the call-state webhook hasn't already
        # set it (caller hung up first and the webhook beat us here). This
        # is what drives the agent_hangup vs caller_hangup chip in the
        # call-history list.
        if not call.hangup_direction:
            call.hangup_direction = 'agent'

        # Whether the agent was talking on it, before it's marked over: the
        # 'ended' event that follows sees a call already completed.
        from app.services.agent_presence import TALKING_STATUSES, release_from_call
        agent_was_talking = call.status in TALKING_STATUSES

        # Always update call status and emit events regardless of SignalWire API result
        call.update_status('completed')
        call.ended_at = call.ended_at or datetime.utcnow()
        if call.answered_at and not call.duration:
            call.duration = int((call.ended_at - call.answered_at).total_seconds())
        # Close any open legs here too: this API-driven end does not reliably
        # trigger SignalWire's 'ended' webhook, so without this the legs (and the
        # call timeline) stay 'active' on a completed call.
        from app.models.call_leg import CallLeg
        CallLeg.end_all_open(call.id, reason='hangup')
        db.session.commit()
        logger.info(f"Call status updated to 'completed' in database")

        # Manual end doesn't reliably trigger the 'ended' webhook (see
        # above), so finalize caller memory here as well (idempotent).
        from app.services.contact_enrichment import finalize_call_memory
        finalize_call_memory(call)

        # Redis queue cleanup: /end sets status='completed' directly, which
        # skips the webhook cleanup path (that runs on SignalWire's 'ended'
        # status callback, which doesn't reliably fire after an API-driven
        # end). Without this, the call lingers in queue:{slug} Redis sets,
        # inflating queue position counts on subsequent calls.
        try:
            from app.services.queue_service import QueueService
            from app.services.redis_service import get_redis_client
            rdb = get_redis_client()
            if rdb and call.signalwire_call_sid:
                QueueService(rdb).remove_call_from_all_queues(call.signalwire_call_sid)
        except Exception as cleanup_err:
            logger.warning(f"Redis queue cleanup failed after /end: {cleanup_err}")

        # Free the agent reserved for it: wrap-up if they were talking.
        if call.assigned_agent_id:
            try:
                release_from_call(call.assigned_agent_id, call, talking=agent_was_talking)
            except Exception as release_err:
                logger.warning(f"end_call: could not free agent {call.assigned_agent_id}: {release_err}")

        # Emit call update so frontend removes from active list
        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

        # Also emit call_ended for comprehensive UI cleanup (matches webhook pattern)
        from app import socketio
        from app.services.ws_rooms import workspace_room
        call_ended_data = {
            'callId': call.id,
            'call_sid': call.signalwire_call_sid,
            'conference_name': call.conference_name,
            'reset_ui': True
        }
        socketio.emit('call_ended', call_ended_data,
                      room=workspace_room(call.workspace_id))

        return jsonify({
            'success': True,
            'call_id': call.id,
            'call_sid': call.signalwire_call_sid,
            'message': 'Call ended successfully' if not sw_api_error else 'Call marked as ended (was already completed on SignalWire)'
        }), 200

    except Exception as e:
        logger.error(f"Failed to end call: {str(e)}")
        logger.error(f"Exception type: {type(e).__name__}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return safe_error('Failed to end call', e, 500)


@calls_bp.route('/<call_sid>/transcript', methods=['GET'])
@require_auth
def get_full_transcript(call_sid):
    """Get the complete transcript for a call."""
    try:
        # Find call
        call = Call.find_by_sid(call_sid)
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # Read gate: owner or privileged (allow_demo_ai_view is ignored).
        # The transcript is the most sensitive read surface.
        owner_check = _require_call_ownership(
            call, request.current_user, allow_demo_ai_view=True
        )
        if owner_check is not None:
            return owner_check

        # Get full transcript
        transcript = Transcription.get_full_transcript(call.id)

        # Get summary if exists
        from app import db
        summary_record = db.session.query(Transcription).filter_by(
            call_id=call.id
        ).filter(Transcription.summary.isnot(None)).first()

        return jsonify({
            'call_sid': call_sid,
            'transcript': transcript,
            'summary': summary_record.to_dict() if summary_record else None
        }), 200

    except Exception as e:
        logger.error(f"Failed to get transcript: {str(e)}")
        return safe_error('Failed to get transcript', e, 500)


@calls_bp.route('/<call_id>/ai-message', methods=['POST'])
@require_auth
@rate_limit('ai-message', 30, 60)
@validate_json('message')
def send_ai_message(call_id):
    """Send a system message to an active AI agent during a call by database ID or SignalWire call_sid.

    This allows agents/supervisors to guide the AI's behavior in real-time.

    Request body:
    {
        "message": "Offer the customer a 20% discount",
        "role": "system"  // optional, defaults to "system"
    }
    """
    logger.info(f"AI MESSAGE REQUEST for call {call_id}")
    try:
        data = request.get_json()
        message_text = data.get('message')
        role = data.get('role', 'system')

        # Hosted-demo content moderation: visitor types this text and
        # the AI agent immediately speaks/acts on it. A slur or threat
        # would be heard by anyone on the call. Reject before it
        # reaches the AI.
        if is_demo_mode():
            ok, reason = is_text_acceptable(message_text)
            if not ok:
                return jsonify({
                    'error': reason,
                    'code': 'moderation_blocked',
                    'field': 'message',
                }), 422

        # Try to find by database ID first (if numeric), then by SignalWire SID
        call = None
        if call_id.isdigit():
            call = db.session.query(Call).filter_by(id=int(call_id)).first()
        if not call:
            call = Call.find_by_sid(call_id)
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # This injects a message the live AI agent immediately speaks or
        # acts on. Without an ownership check any authenticated user (incl.
        # a leased demo persona) could steer another visitor's AI call by
        # guessing an enumerable call id. Only the call's owner or assigned
        # agent (or a supervisor/admin) may do this, mirroring
        # ai_control.inject_system_message's gate.
        owner_check = _require_call_ownership(call, request.current_user)
        if owner_check is not None:
            return owner_check

        # Use the resolved SignalWire SID from the call record, not the
        # caller-supplied identifier (which may be a numeric DB id).
        call_sid = call.signalwire_call_sid
        logger.info(f"Sending AI message to call {call_sid}: role={role}, message={message_text}")

        # Get SignalWire API and send message
        sw_api = get_signalwire_api()
        result = sw_api.send_ai_message(call_sid, message_text, role)

        logger.info(f"AI message sent successfully to call {call_sid}")

        return jsonify({
            'success': True,
            'call_sid': call_sid,
            'message': message_text,
            'role': role,
            'result': result
        }), 200

    except Exception as e:
        logger.error(f"Failed to send AI message: {str(e)}")
        return safe_error('Failed to send AI message', e, 500)


@calls_bp.route('/<call_db_id>/register-ai-leg', methods=['POST'])
@require_internal_auth
@require_call_token
def register_ai_leg(call_db_id):
    """Register the AI agent's B-leg call SID for later use (e.g., takeover).

    Called by the AI agent's capture_base_url callback when it starts handling
    a call. Requires internal HTTP Basic auth (INTERNAL_AUTH creds, falling
    back to WEBHOOK_AUTH) and the call's own token: the route is publicly
    reachable via nginx `location /api`, and without both anyone could
    corrupt takeover routing by registering a bogus B-leg SID on an
    enumerable call id.

    Request body:
    {
        "signalwire_sid": "call-xxxxx"  // The B-leg's call SID
    }
    """
    try:
        data = request.get_json() or {}
        signalwire_sid = data.get('signalwire_sid')

        if not signalwire_sid:
            return jsonify({'error': 'signalwire_sid is required'}), 400

        # Find the active AI leg for this call
        call_id = int(call_db_id)
        ai_leg = CallLeg.query.filter_by(
            call_id=call_id,
            leg_type='ai_agent',
            status='active'
        ).first()

        if ai_leg:
            ai_leg.signalwire_sid = signalwire_sid
            db.session.commit()
            logger.info(f"Registered AI leg SID {signalwire_sid} for call {call_id} (leg {ai_leg.id})")
        else:
            logger.warning(f"No active AI leg found for call {call_id} to register SID {signalwire_sid}")

        # Which AI session is now on the call. Each agent registers on its
        # own render, so in order these are the call's AI handoffs as seen
        # by the receiving side: proof that a transfer actually landed, which
        # transfer-decision telemetry (written by the sender) cannot give.
        # Consecutive registrations by the same agent (re-renders, retries)
        # collapse into one entry, so this stays a handoff history.
        # Call.ai_agent_name is deliberately left alone: outbound SWML keys
        # AGENT_ROUTE_MAP on it.
        agent_name = str(data.get('agent_name') or '').strip()[:80]
        if agent_name:
            from app.models import WebhookEvent
            try:
                last = (
                    WebhookEvent.query
                    .filter_by(call_id=call_id, event_type='ai_session')
                    .order_by(WebhookEvent.created_at.desc(), WebhookEvent.id.desc())
                    .first()
                )
                last_name = (last.payload or {}).get('agent_name') if last is not None and isinstance(last.payload, dict) else None
                if last_name != agent_name:
                    WebhookEvent.log_event(
                        event_type='ai_session',
                        payload={'agent_name': agent_name, 'signalwire_sid': signalwire_sid},
                        call_id=call_id,
                    )
            except Exception as e:
                db.session.rollback()
                logger.warning(f"ai_session record failed for call {call_id} (non-fatal): {e}")

        return jsonify({'success': True}), 200

    except Exception as e:
        logger.error(f"Failed to register AI leg: {str(e)}")
        return safe_error('Failed to register AI leg', e, 500)


@calls_bp.route('/<call_db_id>/sentiment', methods=['POST'])
@require_internal_auth
@require_call_token
def report_sentiment(call_db_id):
    """Receive real-time sentiment updates from AI agents during a call.

    Called by the AI agent's report_sentiment SWAIG tool (fire-and-forget).
    Requires internal HTTP Basic auth (INTERNAL_AUTH creds, falling back to
    WEBHOOK_AUTH) and the call's own token: the route is publicly
    reachable, and without both anyone could set an arbitrary sentiment on
    any call by id (and trigger the sentiment_update broadcast and the
    contact-average recompute).

    Request body:
    {
        "score": 0.7,         // -1.0 to 1.0
        "reason": "Customer expressed satisfaction with resolution"
    }
    """
    try:
        data = request.get_json() or {}
        score = data.get('score')
        reason = data.get('reason', '')

        if score is None:
            return jsonify({'error': 'score is required'}), 400

        # Clamp to valid range
        score = max(-1.0, min(1.0, float(score)))

        call_id = int(call_db_id)
        call = Call.query.get(call_id)
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # Update the call's sentiment score
        call.sentiment_score = score
        db.session.commit()

        logger.info(f"Sentiment update for call {call_id}: {score} ({reason})")

        # Emit real-time socket event so the UI updates immediately
        sentiment_data = {
            'callId': call_id,
            'score': score,
            'reason': reason,
            'timestamp': datetime.utcnow().isoformat(),
        }

        # To the call's workspace: its watchers and assigned agent.
        from app.services.ws_rooms import workspace_room
        socketio.emit('sentiment_update', sentiment_data,
                      room=workspace_room(call.workspace_id))

        # Also update the contact's average sentiment if linked
        if call.contact_id:
            from app.models import Contact
            contact = Contact.query.get(call.contact_id)
            if contact:
                # Average sentiment across all completed calls; no-sentiment calls count as 0 (neutral)
                from sqlalchemy import func, case
                avg = db.session.query(
                    func.avg(case((Call.sentiment_score.isnot(None), Call.sentiment_score), else_=0))
                ).filter(
                    Call.contact_id == call.contact_id,
                    Call.status.in_(['ended', 'completed'])
                ).scalar()
                if avg is not None:
                    contact.average_sentiment = round(float(avg), 2)
                    db.session.commit()

        return jsonify({'success': True}), 200

    except Exception as e:
        logger.error(f"Failed to process sentiment update: {str(e)}")
        return safe_error('Failed to process sentiment update', e, 500)


@calls_bp.route('/<call_db_id>/caller-language', methods=['POST'])
@require_internal_auth
@require_call_token
def update_caller_language(call_db_id):
    """Write-through from the AI's set_caller_language SWAIG tool.

    The tool POSTs here the moment it runs, so Call.caller_language is
    written by code, in real time, on every path. Without it an AI-only
    call, which never reaches the human-queue enqueue path, would end with
    the column NULL even though global_data carried the language.

    Side effect: if the (normalized) language differs from what live
    transcription was started with, the caller-leg session is restarted in
    the new language: a single-language session pinned to en-US turns
    Spanish speech into phonetic garbage (see services/call_language.py).

    Request body: {"language": "es-ES"}   // BCP-47, model-emitted, so validated
    """
    from app.services.call_language import (
        derive_call_language, normalize_language, restart_ai_leg_transcription,
    )
    try:
        data = request.get_json() or {}
        language = normalize_language(data.get('language'))
        if not language:
            # Model-emitted junk ('Spanish', 'null', ...): reject, never persist.
            return jsonify({'error': 'language must be a BCP-47 code'}), 400

        call = Call.query.get(int(call_db_id))
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        if call.needs_translation:
            # A human started live-translate and asserted from_lang
            # (call_control.py); the AI must not override it.
            return jsonify({
                'success': True,
                'caller_language': call.caller_language,
                'skipped': 'human live-translate owns the language',
            }), 200

        # What transcription is currently running as (the derivation every
        # start site uses) decides whether a restart is worth a session gap.
        previous_effective = derive_call_language(call)

        if call.caller_language != language:
            call.caller_language = language
            db.session.commit()
            logger.info(
                f"caller-language: call {call.id} -> {language} (from AI tool)"
            )

        restarted = False
        if language != previous_effective and call.status not in Call.TERMINAL_STATUSES:
            restarted = restart_ai_leg_transcription(call, base_url=get_base_url())

        # Agent desktop shows the language in the call header and translate
        # panel; let it refresh without polling.
        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

        return jsonify({
            'success': True,
            'caller_language': language,
            'transcription_restarted': restarted,
        }), 200

    except Exception as e:
        logger.error(f"Failed to update caller language: {str(e)}")
        return safe_error('Failed to update caller language', e, 500)


@calls_bp.route('/<call_sid>/takeover', methods=['POST'])
@require_auth
def initiate_takeover(call_sid):
    """Take a call over from the AI (app/services/call_takeover).

    Claims the takeover for the requester and returns the join token for the
    call's interaction conference. Nothing about the call changes here: it
    becomes theirs when their line joins the conference, and the caller is
    moved in then. A dial that never connects leaves the AI where it was.

    Returns:
    {
        "dial_address": "/public/agent-conference-swml?token=xxx",
        "token": "...",
        "conference_name": "interaction-...",
        "call_sid": "...",
        "call_id": 123
    }
    """
    from app.models import User
    from app.services import call_takeover
    user = request.current_user
    logger.info(f"TAKEOVER REQUEST for call {call_sid} by user {user.id}")

    try:
        call = Call.find_by_sid(call_sid)
        if not call:
            return jsonify({'error': 'Call not found'}), 404
        # You take over a conversation you're allowed to listen to.
        if not user.has_permission('can_listen_ai_calls'):
            return jsonify({
                'error': 'Missing required permissions',
                'required_permissions': ['can_listen_ai_calls'],
            }), 403
        if not call_takeover.with_the_ai(call):
            return jsonify({'error': "That call isn't with the AI any more."}), 409
        # One call at a time: taking this over would replace the call your
        # status is reserved for (agent_presence).
        from app.services import agent_presence
        from app.services.queue_service import QueueService
        from app.services.redis_service import get_redis_client
        state = QueueService(get_redis_client()).get_agent_status(str(user.id))
        if agent_presence.call_holding(user.id, state) is not None:
            return jsonify({'error': "You're on a call. End it or hand it on before you take over another."}), 409

        join, holder = call_takeover.claim(call, user)
        if join is None:
            holder_user = User.query.execution_options(workspace_bypass=True).filter_by(id=holder).first()
            who = (holder_user.name or holder_user.email) if holder_user else 'Someone else'
            return jsonify({'error': f"{who} is already taking over this call.",
                            'code': 'takeover_taken'}), 409

        # The joining page's credential for telling us, as it unloads, that
        # its leg is gone (conferences.agent_left_conference).
        from app.utils.url_utils import agent_leave_token
        leave_token = agent_leave_token(call.id, user.id, (request.get_json(silent=True) or {}).get('client_id'))
        return jsonify({
            'success': True,
            **join,
            'call_sid': call.signalwire_call_sid,
            'call_id': call.id,
            **({'leave_token': leave_token} if leave_token else {}),
        }), 200

    except Exception as e:
        logger.error(f"Failed to initiate takeover: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to initiate takeover', e, 500)


@calls_bp.route('/<call_sid>/takeover/cancel', methods=['POST'])
@require_auth
def cancel_takeover(call_sid):
    """The supervisor's dial failed or was abandoned: let go of their claim
    so someone else can take the call over (nothing else had changed)."""
    from app.services import call_takeover
    call = Call.find_by_sid(call_sid)
    call_takeover.cancel(call_sid, request.current_user.id, call_id=call.id if call else None,
                         token=(request.get_json(silent=True) or {}).get('token'))
    return jsonify({'success': True}), 200


@calls_bp.route('/<call_id>/decline', methods=['POST'])
@require_auth
def decline_offered_call(call_id):
    """The agent turned down the call they were offered (their banner's
    Decline), or a backup or escalation ring into someone else's call.

    Over HTTP so an expired access token is refreshed and retried. A socket
    message carries the stored token, and an expired one drops the decline:
    the caller waits out the offer on an agent who said no, and that agent
    is put on Break for missing it.
    """
    from app.services.call_offers import decline_offer
    user = request.current_user
    call = None
    if str(call_id).isdigit():
        call = db.session.query(Call).filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call or (user.workspace_id is not None and call.workspace_id != user.workspace_id):
        return jsonify({'error': 'Call not found'}), 404
    try:
        declined = decline_offer(call, user.id)
    except Exception:
        db.session.rollback()
        logger.exception(f"Decline of call {call.id} by agent {user.id} failed")
        return jsonify({'error': "Couldn't decline the call. Try again."}), 500
    if declined is None:
        return jsonify({'error': 'This call is no longer offered to you.'}), 409
    return jsonify({'success': True, 'declined': declined})


TAKE_HOLD_SECONDS = 15


def _take_key(agent_id):
    return f"agent_taking:{agent_id}"


def _hold_take(rdb, agent_id, call_sid) -> bool:
    """Mark this agent as in the middle of taking ``call_sid``. False when
    they are in the middle of taking a different call. Expires by itself, so
    a request that dies cannot lock an agent out. No Redis: no hold.

    The hold carries a token of this request's own (kept on ``flask.g``),
    so a request lets go only of a hold it took: one that fails must not
    clear another tab's.
    """
    from flask import g
    g.take_hold_token = None
    if rdb is None:
        return True
    try:
        token = f"{call_sid}|{secrets.token_hex(8)}"
        if rdb.set(_take_key(agent_id), token, nx=True, ex=TAKE_HOLD_SECONDS):
            g.take_hold_token = token
            return True
        current = rdb.get(_take_key(agent_id))
        if isinstance(current, bytes):
            current = current.decode()
        # The same call again (another tab, a retry) goes on, under the
        # first request's hold.
        return str(current or '').split('|')[0] == str(call_sid)
    except Exception as e:
        logger.warning(f"Take: could not hold for agent {agent_id}: {e}")
        return True


# Delete the hold only if it is still this request's.
_RELEASE_TAKE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _release_take(rdb, agent_id, call_sid=None):
    """Let go of this request's hold, if it took one."""
    from flask import g
    token = getattr(g, 'take_hold_token', None)
    if rdb is None or not token:
        return
    g.take_hold_token = None
    try:
        try:
            rdb.eval(_RELEASE_TAKE, 1, _take_key(agent_id), token)
        except (AttributeError, NotImplementedError):
            # A client with no scripting (the test double).
            current = rdb.get(_take_key(agent_id))
            if isinstance(current, bytes):
                current = current.decode()
            if current == token:
                rdb.delete(_take_key(agent_id))
    except Exception as e:
        logger.warning(f"Take: could not release the hold for agent {agent_id}: {e}")


@calls_bp.route('/<call_id>/take', methods=['POST'])
@require_auth
def take_queued_call(call_id):
    """Take a queued call.

    This endpoint allows an agent to take a call from the queue.
    If the call is already assigned to this agent, it returns success.
    If the call is waiting, it assigns it to this agent.

    Returns the conference info so the agent can dial in.
    """
    logger.info(f"TAKE CALL REQUEST for call {call_id} by user {request.current_user.id}")

    try:
        # Find call by ID
        call = None
        if str(call_id).isdigit():
            call = db.session.query(Call).filter_by(id=int(call_id)).first()
        if not call:
            call = Call.find_by_sid(call_id)
        if not call:
            logger.error(f"Call not found: {call_id}")
            return jsonify({'error': 'Call not found'}), 404

        # Check if call is in a takeable state. A call still with the AI
        # ('ai_active', 'answered') is taken over through /takeover, which
        # checks can_listen_ai_calls and commits only when the taker's line
        # joins; taking it here would skip both.
        takeable_statuses = ['waiting', 'assigned', 'queued']
        if call.status not in takeable_statuses:
            logger.warning(f"Call {call_id} cannot be taken (status={call.status})")
            return jsonify({'error': f'Call cannot be taken (status: {call.status})'}), 400

        # One call at a time, as with takeover: taking a second caller while
        # on a call would put the agent on both, their mic in both
        # conferences, and overwrite the first call's reservation.
        from app.services import agent_presence
        from app.services.redis_service import get_redis_client
        _rdb = get_redis_client()
        # One Take at a time for an agent. The check below reads their
        # status and the claim further down writes it, so two tabs taking
        # two different calls could both pass the check before either wrote.
        if not _hold_take(_rdb, request.current_user.id, call.signalwire_call_sid):
            return jsonify({'error': "You're already taking another call."}), 409
        _state = QueueService(_rdb).get_agent_status(str(request.current_user.id)) if _rdb else {}
        holding = agent_presence.call_holding(request.current_user.id, _state)
        if holding is not None and holding.id != call.id:
            _release_take(_rdb, request.current_user.id, call.signalwire_call_sid)
            return jsonify({'error': "You're on a call. End it or hand it on before you take another."}), 409

        # Atomic claim, as in push-dispatch. Two agents clicking Take at
        # once (or one clicking Take while push-dispatch is mid-claim for
        # someone else) would race a check-then-act on `assigned_agent_id`,
        # each agent's UI convinced it had the call. The UPDATE...WHERE
        # clause makes it impossible to grab a call that's already pinned to
        # a different agent. The OR-equal clause keeps Take idempotent for
        # the assigned agent: refreshing the page or double-clicking won't
        # 409 them.
        from sqlalchemy import text
        user_id = request.current_user.id
        claim_at = datetime.utcnow()
        # Taken again by the agent it's already offered to (another tab, a
        # retry): the same offer, not a new one (below).
        already_theirs = call.status == 'assigned' and call.assigned_agent_id == user_id
        from app.models.call import live_call_claim_guard
        _guard_sql, _guard_binds = live_call_claim_guard()
        claim = db.session.execute(
            text(
                "UPDATE calls SET "
                "  assigned_at = CASE WHEN assigned_agent_id = :uid "
                "    THEN COALESCE(assigned_at, :ts) ELSE :ts END, "
                "  assigned_agent_id = :uid, "
                "  status = 'assigned', "
                "  handler_type = 'human', "
                "  user_id = :uid, "
                "  conference_name = COALESCE(conference_name, :conf) "
                "WHERE id = :id AND ("
                "  assigned_agent_id IS NULL OR assigned_agent_id = :uid"
                ") "
                + _guard_sql +
                "RETURNING id"
            ),
            {
                'uid': user_id,
                'ts': claim_at,
                'id': call.id,
                'conf': f"interaction-{call.signalwire_call_sid}",
                **_guard_binds,
            },
        )
        if not claim.fetchone():
            db.session.rollback()
            # Re-fetch to log who actually owns it (without trusting the
            # potentially-stale in-memory call.assigned_agent_id).
            current = db.session.query(Call.assigned_agent_id).filter_by(id=call.id).scalar()
            logger.warning(
                f"Take: call {call_id} is assigned to agent {current} "
                f"(requesting user {user_id})"
            )
            _release_take(_rdb, user_id, call.signalwire_call_sid)
            return jsonify({'error': 'Call is assigned to another agent'}), 409

        from app.services.interaction_timeline import best_effort, record_queue_offered
        best_effort(record_queue_offered, call, user_id, claim_at)
        # Translation is the taking agent's to need or not.
        from app.services.call_language import flag_translation_if_mismatched
        flag_translation_if_mismatched(call, request.current_user)
        db.session.commit()
        # Refresh so downstream code (emit, response payload) reads the
        # claimed state, not the pre-claim snapshot.
        db.session.refresh(call)

        # Mirror what the auto-dispatch paths do after a successful claim:
        # (1) mark the agent busy in Redis so the router doesn't dispatch
        # them to another call, and (2) remove this call from the queue
        # zsets so the router doesn't pop the same call onto another agent
        # who just went available.
        #
        # Without them:
        #   - the agent stays in agents:available and can be dispatched a
        #     second call
        #   - the taken call lingers in queue zsets, inflating queue-depth
        #     metrics and showing "Assigned to you" banners to newly
        #     available agents (their claim then 409s)
        #   - caller-hangup and watchdog release guards never match (they
        #     key off current_call_id == signalwire_call_sid)
        #
        # Best-effort throughout: a Redis hiccup must not fail an otherwise
        # successful claim.
        try:
            from app.services.redis_service import get_redis_client
            rdb = get_redis_client()
            if rdb:
                qs = QueueService(rdb)
                qs.set_agent_status(
                    str(request.current_user.id),
                    'busy',
                    current_call_id=call.signalwire_call_sid,
                )
                # Remove from queue zsets so push-dispatch can't re-pop this
                # sid onto another agent going available.
                try:
                    qs.remove_call_from_all_queues(call.signalwire_call_sid)
                except Exception as remove_err:
                    logger.warning(
                        f"Take: failed to dequeue call {call.signalwire_call_sid} "
                        f"after claim: {remove_err}"
                    )
        except Exception as e:
            logger.warning(
                f"Take: failed to mark agent {request.current_user.id} busy: {e}"
            )
        # They are marked busy on this call now, which is what stops a
        # second Take from here on.
        _release_take(_rdb, user_id, call.signalwire_call_sid)

        # The Take is an offer like any other: its own (an earlier offer of
        # this call to this agent may already be marked answered, which would
        # pull the caller into the conference with nobody coming), with an
        # answer deadline. Without one, a taker whose line never joins leaves
        # the caller holding until the watchdog. Taking a call already offered
        # to them keeps that offer: replacing it would drop its Answer claim
        # and let a second tab join too.
        if not already_theirs:
            from app.services.call_offers import start_timer
            start_timer(call, request.current_user.id)

        logger.info(f"Call {call_id} taken by agent {request.current_user.id}, conference: {call.conference_name}")

        # Emit queue update to remove from the workspace's queue displays
        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('queue_update', {
            'call': call.to_dict(include_contact=True),
            'queue_id': call.queue_id,
            'action': 'taken',
            'taken_by_agent_id': request.current_user.id
        }, room=workspace_room(call.workspace_id))

        return jsonify({
            'success': True,
            'call_id': call.id,
            'call_sid': call.signalwire_call_sid,
            'conference_name': call.conference_name,
            'message': 'Call assigned successfully'
        }), 200

    except Exception as e:
        logger.error(f"Failed to take call: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        try:
            from app.services.redis_service import get_redis_client
            _release_take(get_redis_client(), request.current_user.id, None)
        except Exception:
            pass
        return safe_error('Failed to take call', e, 500)


def _softphone_end_applies(call, user_id):
    """Whether this person's leg ending ends ``call``: they are the agent
    assigned to it, or hold its live human leg (a takeover), or placed it
    (an outbound call, which has no assigned agent). Anyone else is only
    leaving: a supervisor, a backup, an agent who handed the call on."""
    if call.assigned_agent_id:
        return call.assigned_agent_id == user_id
    leg = (CallLeg.query
           .filter_by(call_id=call.id, leg_type='human_agent', ended_at=None)
           .filter(CallLeg.user_id.isnot(None))
           .order_by(CallLeg.leg_number.desc())
           .first())
    if leg is not None:
        return leg.user_id == user_id
    return call.direction == 'outbound' and call.user_id == user_id


@calls_bp.route('/<call_id>/status', methods=['PUT'])
@require_auth
def update_call_status(call_id):
    """Update call status.

    Called by the frontend when agent joins/leaves the conference.
    This keeps the call status in sync with the actual call state.
    """
    logger.info(f"STATUS UPDATE for call {call_id} by user {request.current_user.id}")

    try:
        data = request.get_json() or {}
        new_status = data.get('status')

        if not new_status:
            return jsonify({'error': 'status is required'}), 400

        # Validate status
        valid_statuses = ['active', 'on_hold', 'ended', 'waiting', 'assigned']
        if new_status not in valid_statuses:
            return jsonify({'error': f'Invalid status: {new_status}'}), 400

        # Find call by ID
        call = None
        if str(call_id).isdigit():
            call = db.session.query(Call).filter_by(id=int(call_id)).first()
        if not call:
            call = Call.find_by_sid(call_id)
        if not call:
            logger.error(f"Call not found: {call_id}")
            return jsonify({'error': 'Call not found'}), 404

        # Mutates status and flips handler_type to human: owner or
        # privileged only (a non-owner could force-flip another visitor's
        # AI call to human-handled and disrupt it).
        owner_check = _require_call_ownership(call, request.current_user)
        if owner_check is not None:
            return owner_check

        old_status = call.status

        # The softphone writes 'ended' when the agent's own leg ends. Only the
        # leg of the person handling the call ends the call. Anyone else's
        # leg ending is just them leaving: a supervisor stepping out of an
        # escalation, a backup leaving, an agent whose call was returned to
        # the queue or transferred on. Supervisors and admins pass the
        # ownership check on any call, so without this each of those would
        # mark a live call ended (and the handling agent's browser would
        # then hang up on the caller).
        #
        # Not resolve_call_handler_id: its last fallback is call.user_id, the
        # call's owner, and inbound calls in clone-and-own are owned by the
        # first user (swml.py), usually the admin. An admin returning a call
        # to the queue would still have "handled" it, and their leg ending
        # would hang up on the caller they had just re-queued.
        # And a queue call in its interaction conference doesn't end when an
        # agent's leg does: it ends by End (POST /end hangs up the caller),
        # the caller hanging up, or the after-conference decision, which puts
        # a caller whose agent's line dropped back at the front of the queue.
        # (A leg ending is also what a failed Answer looks like; ending the
        # call then would strand the caller.) Takeovers aren't
        # queue-dispatched (no assigned agent) and keep the softphone's word.
        if (new_status == 'ended' and call.assigned_agent_id
                and (call.conference_name or '').startswith('interaction-')
                and call.status not in Call.TERMINAL_STATUSES):
            logger.info(f"Call {call_id}: softphone 'ended' noted; the call ends by End, the caller, "
                        f"or the after-conference decision")
            return jsonify({'success': True, 'call_id': call.id, 'status': call.status, 'ignored': True}), 200

        if new_status == 'ended':
            # The AI or the queue still has the caller: a line that never
            # took the call (a takeover refused or given back, an offer that
            # didn't connect) ending isn't the call ending. The sender of an
            # outbound AI call would pass the rule below as its owner and
            # mark the live AI call ended.
            from app.services.call_takeover import with_the_ai
            if with_the_ai(call) or call.status in ('waiting', 'queued', 'assigned'):
                logger.info(f"Call {call_id}: 'ended' from user {request.current_user.id} while the "
                            f"AI or the queue has it ({call.status}); ignored")
                return jsonify({'success': True, 'call_id': call.id, 'status': call.status, 'ignored': True}), 200
            if not _softphone_end_applies(call, request.current_user.id):
                logger.info(
                    f"Call {call_id}: ignoring 'ended' from user "
                    f"{request.current_user.id}, who isn't handling it ({call.status})"
                )
                return jsonify({'success': True, 'call_id': call.id, 'status': call.status, 'ignored': True}), 200

        # A call still with the AI becomes a person's only when their line's
        # join is reported (a takeover: app/services/call_takeover), not when
        # their browser says its dial answered: a line that never reaches the
        # conference would leave the AI talking on a call marked human.
        # 'active' is the line of the agent the call is assigned to
        # connecting. A backup or supervisor joining (a ring accepted after
        # the call was transferred on) would rewrite a call waiting for the
        # transfer's target as active: the target would never be offered it,
        # or their offer's timer would find nothing to do and the caller
        # would hold with no cap.
        if (new_status == 'active' and call.assigned_agent_id
                and call.assigned_agent_id != request.current_user.id):
            logger.info(f"Call {call_id}: 'active' from user {request.current_user.id}, "
                        f"not the assigned agent {call.assigned_agent_id}; ignored")
            return jsonify({'success': True, 'call_id': call.id, 'status': call.status, 'ignored': True}), 200
        # A queue call goes active when the agent's line joins its conference
        # (conferences._track_interaction_member), not when their browser's
        # dial answers: the pre-join summary plays in between. Marked active
        # here, a line lost during it would leave a call nobody had joined,
        # past the offer's expiry that puts the caller back in line. The answer still
        # takes the banner down in the agent's other tabs now, not at the
        # join, so another tab can't answer it again meanwhile.
        if (new_status == 'active' and call.status == 'assigned'
                and (call.conference_name or '').startswith('interaction-')):
            from app.services.call_offers import mark_connected, withdraw
            # The briefing that plays before the join gets its own time on
            # the offer's clock (call_offers.BRIEFING_ALLOWANCE_SECONDS).
            mark_connected(call, call.assigned_agent_id)
            withdraw(call.assigned_agent_id, call.id, 'answered')
            return jsonify({'success': True, 'call_id': call.id, 'status': call.status,
                            'ignored': True}), 200
        from app.services.call_takeover import with_the_ai
        if new_status == 'active' and with_the_ai(call):
            logger.info(f"Call {call_id}: 'active' from a browser while the call is with the AI; "
                        f"a takeover commits on the join")
            return jsonify({'success': True, 'call_id': call.id, 'status': call.status, 'ignored': True}), 200

        # Update status through the model so the durable handling timeline is
        # written in the same transaction as the compatibility Call fields.
        call.handler_type = 'human'

        # If becoming active, mark answered time
        if new_status == 'active' and not call.answered_at:
            call.answered_at = datetime.utcnow()

        call.update_status(new_status)

        db.session.commit()
        logger.info(f"Call {call_id} status updated: {old_status} -> {new_status}")

        # Answered: take the banner down in the agent's other tabs, through
        # the same room it came in on (call_offers). They also clear on the
        # workspace call_update, but a tab that gets one and not the other
        # would keep an answered call's banner up until someone clicked it.
        if new_status == 'active' and old_status == 'assigned' and call.assigned_agent_id:
            from app.services.call_offers import withdraw
            withdraw(call.assigned_agent_id, call.id, 'answered')

        # This is the agent desktop's authoritative end-of-call write:
        # CallFabricContext posts status='ended' from the SDK teardown
        # handlers because SignalWire's call-state webhook may be delayed or
        # not arrive. Without finalizing here, a
        # call ended this way never reconciles stats, never enters the
        # interaction digest, and never reaches the history index. No-ops for
        # non-terminal statuses.
        from app.services.contact_enrichment import finalize_call_memory
        finalize_call_memory(call)

        # Emit update to the call's workspace
        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('call_update', {
            'call': call.to_dict(include_contact=True)
        }, room=workspace_room(call.workspace_id))

        return jsonify({
            'success': True,
            'call_id': call.id,
            'status': call.status
        }), 200

    except Exception as e:
        logger.error(f"Failed to update call status: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to update call status', e, 500)


@calls_bp.route('/<call_id>/timeline', methods=['GET'])
@require_auth
def get_call_timeline(call_id):
    """Return the measured queue and handling history for one interaction."""
    call = None
    if str(call_id).isdigit():
        call = db.session.query(Call).filter_by(id=int(call_id)).first()
    if not call:
        call = Call.find_by_sid(call_id)
    if not call:
        return jsonify({'error': 'Call not found'}), 404

    owner_check = _require_call_ownership(call, request.current_user)
    if owner_check is not None:
        return owner_check

    from app.models import HandlingSegment, Queue, QueueAttempt, User
    attempts = (
        QueueAttempt.query.filter_by(call_id=call.id)
        .order_by(QueueAttempt.attempt_number.asc())
        .all()
    )
    segments = (
        HandlingSegment.query.filter_by(call_id=call.id)
        .order_by(HandlingSegment.started_at.asc())
        .all()
    )
    agent_ids = {
        agent_id
        for attempt in attempts
        for agent_id in (
            attempt.last_offered_agent_id,
            attempt.last_declined_agent_id,
            attempt.accepted_agent_id,
        )
        if agent_id is not None
    } | {
        segment.agent_id for segment in segments if segment.agent_id is not None
    }
    agents = {
        user.id: (user.name or user.email)
        for user in User.query.filter(User.id.in_(agent_ids)).all()
    } if agent_ids else {}
    queue_ids = {attempt.queue_id for attempt in attempts if attempt.queue_id is not None}
    queues = {
        queue.id: queue.display_name
        for queue in Queue.query.filter(Queue.id.in_(queue_ids)).all()
    } if queue_ids else {}

    attempt_rows = []
    for attempt in attempts:
        row = attempt.to_dict()
        row.update({
            'queueDisplayName': queues.get(attempt.queue_id),
            'lastOfferedAgentName': agents.get(attempt.last_offered_agent_id),
            'lastDeclinedAgentName': agents.get(attempt.last_declined_agent_id),
            'acceptedAgentName': agents.get(attempt.accepted_agent_id),
        })
        attempt_rows.append(row)
    segment_rows = []
    for segment in segments:
        row = segment.to_dict()
        row['agentName'] = agents.get(segment.agent_id)
        segment_rows.append(row)

    # AI tool invocations. These are broadcast live on the Event Stream while
    # a call is open, but the always-on producer (/post-prompt swaig_log)
    # fires as the AI session ends, which for an AI-only call is the moment
    # the desktop unmounts that panel. Serving the persisted rows here is what
    # makes the default path observable at all after hangup.
    from app.models import WebhookEvent
    tool_events = (
        WebhookEvent.query
        .filter_by(call_id=call.id, event_type='ai_tool_call')
        .order_by(WebhookEvent.created_at.asc())
        .all()
    )
    tool_rows = []
    for event in tool_events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        tool_rows.append({
            'id': event.id,
            'functionName': payload.get('function_name'),
            'arguments': payload.get('arguments') or {},
            'source': payload.get('source'),
            # The platform's clock for the invocation: what a live event for
            # the same call carries, so a viewer can tell the two are one.
            'epochTime': payload.get('epoch_time'),
            'at': event.created_at.isoformat() if event.created_at else None,
        })

    # Resolved transfer destinations (POST /api/internal/transfer-decision).
    # Distinct from aiToolCalls: that list says which tool the model called;
    # this one says where the caller actually went.
    transfer_events = (
        WebhookEvent.query
        .filter_by(call_id=call.id, event_type='ai_transfer')
        .all()
    )
    # Decision order (payload.seq, counted by the agents), then arrival.
    def _transfer_key(event):
        payload = event.payload if isinstance(event.payload, dict) else {}
        seq = payload.get('seq')
        return (seq if isinstance(seq, int) else 10**9, event.created_at or datetime.min, event.id)
    transfer_events.sort(key=_transfer_key)
    transfer_rows = []
    for event in transfer_events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        transfer_rows.append({
            'id': event.id,
            'tool': payload.get('tool'),
            'target': payload.get('target'),
            'department': payload.get('department'),
            'sourceAgent': payload.get('source_agent'),
            'fellThrough': bool(payload.get('fell_through')),
            # Why a fall-through happened: ABSENT (no option named),
            # CONFIRM_DECLINED (asked, chose the assistant), CONFIRM_UNRESOLVED
            # (asked twice, unclear). The UI must not call a decline a default.
            'evidence': payload.get('evidence'),
            'seq': payload.get('seq'),
            'at': event.created_at.isoformat() if event.created_at else None,
        })

    return jsonify({
        'callId': call.id,
        'signalwireCallId': call.signalwire_call_sid,
        'transport': call.transport,
        'queueAttempts': attempt_rows,
        'handlingSegments': segment_rows,
        'aiToolCalls': tool_rows,
        'aiTransfers': transfer_rows,
        # Which AI agents took the call, in order, from each agent's own
        # register-ai-leg (the receiving side; see ai_session events).
        'aiSessions': [
            {
                'id': e.id,
                'agentName': (e.payload or {}).get('agent_name'),
                'at': e.created_at.isoformat() if e.created_at else None,
            }
            for e in (
                WebhookEvent.query
                .filter_by(call_id=call.id, event_type='ai_session')
                .order_by(WebhookEvent.created_at.asc(), WebhookEvent.id.asc())
                .all()
            )
            if isinstance(e.payload, dict) and (e.payload or {}).get('agent_name')
        ],
    })


@calls_bp.route('/<call_id>/legs', methods=['GET'])
@require_auth
def get_call_legs(call_id):
    """Get all legs for a call."""
    try:
        # Find call by ID or SID
        call = None
        if call_id.isdigit():
            call = db.session.query(Call).filter_by(id=int(call_id)).first()
        if not call:
            call = Call.find_by_sid(call_id)
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # Get all legs
        legs = CallLeg.get_legs_for_call(call.id)

        return jsonify({
            'call_id': call.id,
            'call_sid': call.signalwire_call_sid,
            'legs': [leg.to_dict() for leg in legs]
        }), 200

    except Exception as e:
        logger.error(f"Failed to get call legs: {str(e)}")
        return safe_error('Failed to get call legs', e, 500)


# =============================================================================
# Call Wrap-up
# =============================================================================

# Disposition codes: short slugs the agent picks during wrap-up. Kept as a
# Python constant so the list is reviewable in code; admin-configurable
# storage could move to system_config without breaking this contract.
DISPOSITION_CODES = [
    {'code': 'resolved',           'label': 'Resolved',             'description': "Caller's issue was handled."},
    {'code': 'transferred',        'label': 'Transferred',          'description': 'Routed to another agent or department.'},
    {'code': 'callback-scheduled', 'label': 'Callback scheduled',   'description': 'Will call the contact back later.'},
    {'code': 'escalated',          'label': 'Escalated',            'description': 'Passed up to a supervisor.'},
    {'code': 'sales-opportunity',  'label': 'Sales opportunity',    'description': 'Lead worth following up on.'},
    {'code': 'technical-issue',    'label': 'Technical issue',      'description': 'Could not resolve due to a technical limitation.'},
    {'code': 'no-answer',          'label': 'No answer / voicemail', 'description': 'Outbound only. Call went unanswered or to voicemail.'},
    {'code': 'wrong-number',       'label': 'Wrong number',         'description': 'Misrouted or invalid contact.'},
    {'code': 'spam',               'label': 'Spam / robocall',      'description': 'Unsolicited or automated.'},
    {'code': 'abandoned',          'label': 'Abandoned',            'description': 'Caller dropped before resolution.'},
    {'code': 'other',              'label': 'Other',                'description': 'Something else. See notes.'},
]
DISPOSITION_CODE_SET = {d['code'] for d in DISPOSITION_CODES}


@calls_bp.route('/dispositions', methods=['GET'])
@require_auth
def list_dispositions():
    """Return the disposition code dictionary for the wrap-up dropdown."""
    return jsonify({'dispositions': DISPOSITION_CODES}), 200


@calls_bp.route('/<call_id>/wrap-up', methods=['PUT'])
@require_auth
def update_wrap_up(call_id):
    """Save the agent's wrap-up: disposition code, notes, or both.

    Either field is optional individually; sending neither is a no-op
    (still returns 200 so a debounced UI doesn't churn). The first time
    *anything* is saved we stamp `wrapped_up_at`; subsequent edits update
    the values but leave the original timestamp alone so reporting can
    answer "when was wrap-up first completed."
    """
    try:
        data = request.get_json() or {}
        disposition_code = data.get('disposition_code')
        agent_notes = data.get('agent_notes')

        # Validate disposition early: reject anything we don't recognise so
        # we don't pollute reporting with typos. None / empty string clears.
        if disposition_code is not None and disposition_code != '' \
                and disposition_code not in DISPOSITION_CODE_SET:
            return jsonify({
                'error': f'Unknown disposition code: {disposition_code}',
                'valid_codes': sorted(DISPOSITION_CODE_SET),
            }), 400

        # Notes have a generous size cap to prevent abuse / accidents.
        if agent_notes is not None and len(agent_notes) > 5000:
            return jsonify({'error': 'agent_notes must be 5000 characters or fewer'}), 400

        # Agent notes are free text a visitor types and that surfaces in the
        # shared CRM, so moderate them in demo mode, as with contact fields
        # and AI-message injects.
        if is_demo_mode() and agent_notes:
            ok, reason = is_text_acceptable(agent_notes)
            if not ok:
                return jsonify({
                    'error': reason,
                    'code': 'moderation_blocked',
                    'field': 'agent_notes',
                }), 422

        # Look up by numeric ID first, then SignalWire call_sid.
        # FOR UPDATE: this handler and the post-prompt webhook both
        # read-merge-write disposition/notes/wrap_up_source; the row lock
        # makes "human wins" atomic instead of commit-order luck.
        call = None
        if str(call_id).isdigit():
            call = db.session.query(Call).filter_by(
                id=int(call_id)).with_for_update().first()
        if not call:
            call = db.session.query(Call).filter_by(
                signalwire_call_sid=call_id).with_for_update().first()
        if not call:
            return jsonify({'error': 'Call not found'}), 404

        # Wrap-up writes notes and disposition onto a call: owner or
        # privileged only (call ids are enumerable).
        owner_check = _require_call_ownership(call, request.current_user)
        if owner_check is not None:
            return owner_check

        changed = False
        if 'disposition_code' in data:
            new_disp = disposition_code or None  # treat empty string as clear
            if call.disposition_code != new_disp:
                call.disposition_code = new_disp
                changed = True
        if 'agent_notes' in data:
            new_notes = agent_notes or None
            if call.agent_notes != new_notes:
                call.agent_notes = new_notes
                changed = True

        if changed and not call.wrapped_up_at:
            call.wrapped_up_at = datetime.utcnow()

        if changed:
            # A human edited the wrap-up: claim provenance so the
            # "Captured by AI" badge turns off for good (not just this session).
            call.wrap_up_source = 'agent'
            db.session.commit()
            logger.info(
                "Wrap-up saved for call %s: disposition=%s notes_len=%s",
                call.id,
                call.disposition_code,
                len(call.agent_notes) if call.agent_notes else 0,
            )

            # Notify other clients viewing this contact / call so the panel updates live.
            from app.services.callcenter_socketio import emit_call_update
            emit_call_update(call)

        return jsonify({
            'success': True,
            'call': {
                'id': call.id,
                'disposition_code': call.disposition_code,
                'agent_notes': call.agent_notes,
                'wrapped_up_at': call.wrapped_up_at.isoformat() if call.wrapped_up_at else None,
                'wrap_up_source': call.wrap_up_source,
            },
        }), 200

    except Exception as e:
        logger.error(f"Failed to save wrap-up: {str(e)}")
        return safe_error('Failed to save wrap-up', e, 500)


@calls_bp.route('/cleanup-stale', methods=['POST'])
@require_auth
# Deliberately not SUPERVISORY_ROLES: a bulk status sweep is maintenance, no
# frontend surface calls it, and hosted visitors have no reason to reach it.
# Same reasoning as @require_full_admin on /api/admin/clear-calls.
@require_role('supervisor', 'admin')
def cleanup_stale_calls():
    """Clean up stale calls that are stuck in ringing/active status.

    Marks calls as 'ended' if they've been in ringing/active status for too long.
    This handles cases where webhooks didn't fire properly.

    This ends live calls across every user in scope, so it is restricted to
    supervisor/admin. The ``force=true`` shortcut (end every call in a live
    status regardless of age) is blocked in demo mode for unscoped platform
    users, for whom one request would end every visitor's in-progress call;
    inside a workspace it reaches only that workspace's calls.

    Query params:
    - force=true: Clean every ringing/active/connecting/ai_active call
      regardless of age (for dev)
    - max_age_minutes=N: Override the default 60 minute threshold
    """
    try:
        force = request.args.get('force', 'false').lower() == 'true'
        max_age_minutes = request.args.get('max_age_minutes', 60, type=int)

        # Force cleanup is fine inside a workspace (the calls query below
        # runs auto-scoped, so a visitor admin only ends their own
        # in-progress calls) but stays blocked for unscoped platform users in
        # hosted mode, where one request would end every visitor's live call.
        if (
            force and is_demo_mode()
            and getattr(request.current_user, 'workspace_id', None) is None
        ):
            return jsonify({
                'error': 'Force cleanup is disabled platform-wide on the hosted demo.',
                'code': 'demo_blocked',
            }), 403

        if force:
            # Every call in a live status, regardless of age
            stale_calls = db.session.query(Call).filter(
                Call.status.in_(['ringing', 'active', 'connecting', 'ai_active'])
            ).all()
        else:
            # Find calls stuck in non-terminal states for more than max_age_minutes
            cutoff_time = datetime.utcnow() - timedelta(minutes=max_age_minutes)
            stale_calls = db.session.query(Call).filter(
                Call.status.in_(['ringing', 'active', 'connecting', 'ai_active']),
                Call.created_at < cutoff_time
            ).all()

        cleaned_count = 0
        for call in stale_calls:
            logger.info(f"Cleaning up stale call {call.id}: status={call.status}, created={call.created_at}")
            call.update_status('ended')
            cleaned_count += 1

        db.session.commit()

        # Reaped calls still get memory finalization: their summaries (if
        # any) should reach the digest/index like any end.
        from app.services.contact_enrichment import finalize_call_memory
        for call in stale_calls:
            finalize_call_memory(call)

        # Emit updates for cleaned calls
        from app.services.callcenter_socketio import emit_call_update
        for call in stale_calls:
            emit_call_update(call)

        logger.info(f"Cleaned up {cleaned_count} stale calls")

        return jsonify({
            'success': True,
            'cleaned_count': cleaned_count,
            'calls': [{'id': c.id, 'status': c.status} for c in stale_calls]
        }), 200

    except Exception as e:
        logger.error(f"Failed to cleanup stale calls: {str(e)}")
        return safe_error('Failed to cleanup stale calls', e, 500)


@calls_bp.route('/my-stats', methods=['GET'])
@require_auth
def get_my_stats():
    """Get real-time stats for the current agent."""
    try:
        # @require_auth sets request.current_user (a User object); there is
        # no request.user_id.
        user_id = request.current_user.id
        today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

        from app.services.interaction_timeline import get_agent_performance
        performance = get_agent_performance(
            today_start, workspace_id=request.current_user.workspace_id,
        ).get(user_id, {})
        calls_today = performance.get('calls_handled', 0)
        avg_handle_time = performance.get('average_handle_time', 0)

        # Queue depth across all queues
        total_queue_depth = 0
        longest_wait = 0
        try:
            queue_service = QueueService(redis_client)
            waiting_calls = db.session.query(Call).filter(
                Call.status.in_(['waiting', 'queued', 'assigned'])
            ).all()
            total_queue_depth = len(waiting_calls)
            for call in waiting_calls:
                wait = call.wait_time_seconds
                if wait > longest_wait:
                    longest_wait = wait
        except Exception as exc:
            # Redis may not be available: fall back to zero counts so the
            # rest of the dashboard still renders. Worth knowing in logs.
            logger.warning("queue depth lookup failed (Redis unavailable?): %s", exc)

        return jsonify({
            'success': True,
            'stats': {
                'callsToday': calls_today,
                'avgHandleTime': int(avg_handle_time),
                'queueDepth': total_queue_depth,
                'longestWait': longest_wait,
            }
        }), 200

    except Exception as e:
        logger.error(f"Failed to get agent stats: {str(e)}")
        return safe_error('Failed to get agent stats', e, 500)
